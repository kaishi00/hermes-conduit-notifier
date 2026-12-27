import { strict as assert } from 'node:assert';
import { test } from 'node:test';

import { E2E_MAX_AGE_S, E2E_MAX_FUTURE_S, SESSION_KEY_MAX_BYTES, callPushFor, clientNetwork, notificationFor, phoneBackgroundPushFor, safePath, settlePushFor, shouldDeliver, validateEnvelope, validateEvent, validateDecision } from '../src/server.mjs';
import { normalizePreferences } from '../src/store.mjs';

const preferences = { show_previews: true, completion_sound: false };

const clarifyDecision = {
  kind: 'clarify',
  request_id: 'conduit-push-abc123',
  question: 'Which color?',
  choices: ['Red', 'Blue'],
};

const approvalDecision = {
  kind: 'approval',
  session_key: 'sess-1',
  description: 'Run a dangerous shell command',
  choices: ['once', 'deny'],
};

test('notificationFor embeds the decision in body.conduit only; top-level stays routing-only', () => {
  const event = {
    eventId: 'approval:12345678',
    type: 'approval.needed',
    sessionId: 'sess-1',
    profile: 'default',
    decision: approvalDecision,
  };
  const { payload } = notificationFor(event, preferences);
  // body.conduit is the canonical rich payload the iOS notification path reads.
  assert.equal(payload.body.conduit.decision.kind, 'approval');
  assert.equal(payload.body.conduit.decision.session_key, 'sess-1');
  assert.equal(payload.body.conduit.decision.description, 'Run a dangerous shell command');
  assert.deepEqual(payload.body.conduit.decision.choices, ['once', 'deny']);
  // The top-level conduit copy is a ROUTING STUB: duplicating the structured
  // decision there once doubled its byte cost against the APNs size guard.
  assert.equal(payload.conduit.decision, undefined);
  assert.deepEqual(payload.conduit, {
    type: 'approval.needed',
    session_id: 'sess-1',
    profile: 'default',
    gateway: undefined,
  });
});

test('notificationFor omits decision when the event has none', () => {
  const event = { eventId: 'response:12345678', type: 'response.ready', sessionId: 'sess-1', profile: 'default' };
  const { payload } = notificationFor(event, preferences);
  assert.equal(payload.conduit.decision, undefined);
  assert.equal(payload.body.conduit.decision, undefined);
});

test('notificationFor drops a malformed decision so the notification degrades to a routing stub', () => {
  const event = {
    eventId: 'approval:12345678',
    type: 'approval.needed',
    sessionId: 'sess-1',
    profile: 'default',
    decision: { kind: 'approval', description: 'no session key' }, // not answerable
  };
  const { payload } = notificationFor(event, preferences);
  assert.equal(payload.conduit.decision, undefined);
});

test('notificationFor gates decision on the dedicated decision_cards preference', () => {
  const event = {
    eventId: 'approval:12345678',
    type: 'approval.needed',
    sessionId: 'sess-1',
    profile: 'default',
    decision: approvalDecision,
  };
  // Decision cards are independent of show_previews: previews-off users who
  // left decision_cards on still get answerable cards...
  const previewsOff = notificationFor(event, { show_previews: false, completion_sound: false });
  assert.ok(previewsOff.payload.body.conduit.decision, 'previews-off must not disable decision cards');
  assert.equal(previewsOff.payload.aps.alert.body.includes('Run a dangerous'), false, 'banner text stays generic');
  // ...and turning just decision_cards off keeps the payload content-free.
  const cardsOff = notificationFor(event, { show_previews: true, decision_cards: false, completion_sound: false });
  assert.equal(cardsOff.payload.conduit.decision, undefined);
  assert.equal(cardsOff.payload.body.conduit.decision, undefined);
  // Legacy installations whose stored preferences predate the key default on.
  const legacy = notificationFor(event, { show_previews: false, completion_sound: false });
  assert.ok(legacy.payload.body.conduit.decision !== undefined);
});

test('notificationFor degrades to a routing stub when the payload would exceed the APNs cap', () => {
  const event = {
    eventId: 'approval:12345678',
    type: 'approval.needed',
    sessionId: 'sess-1',
    profile: 'default',
    title: 'Approval needed',
    // A multi-byte alert body, a 500-char multi-byte description and a
    // session key at its 512-byte cap push the encoded payload past the
    // relay's budget under the 4 KB APNs cap.
    body: '€'.repeat(500),
    decision: { ...approvalDecision, session_key: 's'.repeat(512), description: '€'.repeat(500) },
  };
  const { payload } = notificationFor(event, preferences);
  assert.equal(payload.body.conduit.decision, undefined, 'oversized decision must be dropped');
  assert.equal(payload.conduit.decision, undefined);
  assert.equal(payload.conduit.session_id, 'sess-1', 'routing stub must survive');
  assert.ok(Buffer.byteLength(JSON.stringify(payload)) <= 3800);

  // A hosted room's approval keeps its room id, as the sealed fallback does,
  // so the tap still opens the room (hermes-conduit#2064).
  const inRoom = notificationFor({ ...event, room: { id: 'conduit-1' } }, preferences).payload;
  assert.equal(inRoom.body.conduit.decision, undefined);
  assert.deepEqual(inRoom.body.conduit.room, { id: 'conduit-1' });
  assert.equal(inRoom.conduit.room, undefined, 'the top-level copy stays routing-only');
  assert.ok(Buffer.byteLength(JSON.stringify(inRoom)) <= 3800);
});

test('an approval decision keeps its push_answers marker but never a command', () => {
  const decision = validateDecision({ ...approvalDecision, push_answers: true, command: 'rm -rf /', command_sha: 'a'.repeat(64) }, 'approval.needed');
  assert.equal(decision.push_answers, true);
  assert.equal(decision.command, undefined);
  assert.equal(decision.command_sha, undefined);
  assert.equal(validateDecision({ ...approvalDecision, push_answers: 'yes' }, 'approval.needed').push_answers, undefined);
});

test('validateDecision only accepts approval decisions on approval events', () => {
  assert.equal(validateDecision(approvalDecision, 'approval.needed').kind, 'approval');
  // Clarify is its own contract, bound to input.needed with a plugin-minted
  // request id; it may not ride an approval event.
  assert.equal(validateDecision(clarifyDecision, 'approval.needed'), undefined);
  // Kind and event type must agree.
  assert.equal(validateDecision(approvalDecision, 'input.needed'), undefined);
  assert.equal(validateDecision(approvalDecision, 'response.ready'), undefined);
  assert.equal(validateDecision({ kind: 'sudo', session_key: 's', description: 'd', choices: ['once'] }, 'approval.needed'), undefined);
});

test('validateDecision accepts the clarify contract on input events', () => {
  assert.deepEqual(
    validateDecision(clarifyDecision, 'input.needed'),
    { kind: 'clarify', request_id: 'conduit-push-abc123', question: 'Which color?', choices: ['Red', 'Blue'] },
  );
  // Answerability (request id) and display text (question) are both required.
  assert.equal(validateDecision({ kind: 'clarify', question: 'Which color?' }, 'input.needed'), undefined);
  assert.equal(validateDecision({ kind: 'clarify', request_id: 'conduit-push-abc123' }, 'input.needed'), undefined);
  // Open-ended clarifies (no choices) are valid.
  assert.deepEqual(
    validateDecision({ kind: 'clarify', request_id: 'conduit-push-abc123', question: 'What next?' }, 'input.needed'),
    { kind: 'clarify', request_id: 'conduit-push-abc123', question: 'What next?' },
  );
});

test('clarify request IDs match the poll/respond route grammar without truncation', () => {
  const valid = { kind: 'clarify', request_id: 'Abc_123-x', question: 'What next?' };
  assert.equal(validateDecision(valid, 'input.needed').request_id, valid.request_id);
  for (const requestId of ['abc', 'abc/def', 'abc def', 'a'.repeat(129), 'é'.repeat(4)]) {
    assert.equal(validateDecision({ ...valid, request_id: requestId }, 'input.needed'), undefined, requestId);
  }
});

test('validateDecision whitelists choices to the approval vocabulary', () => {
  const injected = validateDecision(
    { ...approvalDecision, choices: ['once', 'deny', 'not-a-real-choice', 'free text'] },
    'approval.needed',
  );
  assert.deepEqual(injected.choices, ['once', 'deny']);
  // All-invalid choices degrade the whole decision to a routing stub.
  assert.equal(
    validateDecision({ ...approvalDecision, choices: ['bogus'] }, 'approval.needed'),
    undefined,
  );
  // Missing or empty choices likewise.
  assert.equal(validateDecision({ kind: 'approval', session_key: 's', description: 'd' }, 'approval.needed'), undefined);
});

test('validateDecision rejects missing display text or session key', () => {
  assert.equal(validateDecision({ kind: 'approval', session_key: 's', choices: ['once'] }, 'approval.needed'), undefined);
  assert.equal(validateDecision({ kind: 'approval', description: 'd', choices: ['once'] }, 'approval.needed'), undefined);
  assert.equal(validateDecision(undefined, 'approval.needed'), undefined);
  // Unknown fields are never echoed into the payload.
  const clean = validateDecision({ ...approvalDecision, command: 'secret' }, 'approval.needed');
  assert.equal(clean.command, undefined);
});

test('validateEvent passes a bounded decision through', () => {
  const event = validateEvent({
    type: 'approval.needed',
    event_id: 'approval:12345678',
    session_id: 'sess-1',
    decision: { kind: 'approval', session_key: 'sess-1', description: 'd'.repeat(900), choices: ['once', 'deny', 'x'.repeat(200)] },
  });
  assert.equal(event.decision.kind, 'approval');
  assert.equal(event.decision.session_key, 'sess-1');
  assert.equal(event.decision.description.length, 500);
  assert.deepEqual(event.decision.choices, ['once', 'deny'], 'unknown choice strings are filtered');
});

test('a push names the bot by its name, not its profile id', () => {
  const event = validateEvent({ type: 'response.ready', event_id: 'ready:12345678', session_id: 'sess-1', profile: 'default', profile_name: ' Nova ' });
  const { payload } = notificationFor(event, { show_previews: false, completion_sound: false });
  assert.equal(payload.aps.alert.body, 'Nova has finished responding.\nSession: sess-1', 'the copy names the bot, so the profile line goes (issue 2540)');
  assert.equal(payload.conduit.profile, 'default', 'routing keeps the profile id');
  assert.equal(payload.conduit.profile_name, 'Nova');
  assert.equal(payload.body.conduit.profile_name, 'Nova');
  const unnamed = notificationFor(validateEvent({ type: 'response.ready', event_id: 'ready:12345679', session_id: 'sess-1', profile: 'default' }),
    { show_previews: false, completion_sound: false });
  assert.equal(unnamed.payload.aps.alert.body, 'Hermes has finished responding.\nSession: sess-1', 'the main bot as Conduit names it');
  const scout = notificationFor(validateEvent({ type: 'response.ready', event_id: 'ready:12345680', session_id: 'sess-1', profile: 'scout', title: 'Scout', session_title: 'Scout' }),
    { show_previews: false, show_chat_names: true, completion_sound: false });
  assert.equal(scout.payload.aps.alert.title, 'Scout');
  assert.equal(scout.payload.aps.alert.body, 'Scout has finished responding.\nSession: sess-1', 'the title and the body agree');
  assert.equal('profile_name' in unnamed.payload.conduit, false);
});

test('Chat names titles a push with its chat, never with Hermes\' words (#1415)', () => {
  const base = { event_id: 'ready:22345678', session_id: 'sess-1', profile: 'segundo-cerebro', profile_name: 'Segundo Cérebro', session_title: 'Pesquisa de Skills' };
  const names = { show_previews: false, show_chat_names: true, completion_sound: false };
  const ready = notificationFor(validateEvent({ ...base, type: 'response.ready', title: 'Pesquisa de Skills', body: 'Found five repos.' }), names);
  assert.equal(ready.payload.aps.alert.title, 'Pesquisa de Skills');
  assert.equal(ready.payload.aps.alert.body, 'Segundo Cérebro has finished responding.\nSession: sess-1');
  assert.equal('subtitle' in ready.payload.aps.alert, false, 'the body names the profile already');
  const approval = notificationFor(validateEvent({ ...base, type: 'approval.needed', title: 'Approval needed · Pesquisa de Skills' }), names);
  assert.equal(approval.payload.aps.alert.title, 'Approval needed · Pesquisa de Skills');
  const prompt = notificationFor(validateEvent({ type: 'approval.needed', event_id: 'appr:22345679', title: 'rm -rf build' }), names);
  assert.equal(prompt.payload.aps.alert.title, 'Approval needed', 'a title with no chat title behind it stays generic');
  const beforeTheFlag = notificationFor(validateEvent({ ...base, type: 'response.ready', title: 'Pesquisa de Skills' }), normalizePreferences({}));
  assert.equal(beforeTheFlag.payload.aps.alert.title, 'Response ready', 'a preference from before Chat names stays Generic (hermes-conduit 3592)');
  const generic = notificationFor(validateEvent({ ...base, type: 'response.ready', title: 'Pesquisa de Skills' }),
    normalizePreferences({ show_chat_names: false }));
  assert.equal(generic.payload.aps.alert.title, 'Response ready', 'Generic when picked');
  assert.equal(normalizePreferences({ show_chat_names: true }).show_chat_names, true, 'stored with the other preferences');
});

test('A push says where its chat lives: its job, workstream or project', () => {
  const names = { show_previews: false, show_chat_names: true, completion_sound: false };
  const previews = { show_previews: true, show_chat_names: true, completion_sound: false };
  const base = { event_id: 'ready:32345678', session_id: 'sess-1', profile: 'kaleb', profile_name: 'Kaleb' };
  const title = (extra, preferences = names) => notificationFor(validateEvent({ ...base, type: 'response.ready', ...extra }), preferences).payload.aps.alert;
  assert.equal(title({ session_title: 'Fix the login bug', place: 'Conduit' }).title, 'Conduit · Fix the login bug');
  assert.equal(title({ place: 'Daily digest' }).title, 'Daily digest', 'a run with no title yet is its job');
  assert.equal(title({ session_title: 'Daily digest · Nov 29 08:00', place: 'Daily digest' }).title, 'Daily digest · Nov 29 08:00');
  assert.equal(title({ session_title: 'Kaleb', place: 'W3 · Fix the export' }).title, 'W3 · Fix the export', 'a Bot Chat names its work');
  const approval = notificationFor(validateEvent({ ...base, type: 'approval.needed', session_title: 'Deploy', place: 'Conduit' }), names);
  assert.equal(approval.payload.aps.alert.title, 'Approval needed · Conduit · Deploy');
  const full = title({ title: 'Fix the login bug', body: 'Done.', session_title: 'Fix the login bug', place: 'Conduit' }, previews);
  assert.equal(full.subtitle, 'Conduit · Kaleb', 'Full previews keeps the plugin\'s title and says the place under it');
  assert.equal(title({ session_title: 'Trip' }).title, 'Trip', 'no place: as before');
  const call = validateEvent({ type: 'call.requested', event_id: 'call:32345678', place: 'Conduit' });
  assert.equal('place' in call, false, 'only a chat turn\'s pushes carry it');
});

test('Full previews names the profile in the subtitle (#1415)', () => {
  const event = (extra) => validateEvent({ type: 'response.ready', event_id: `ready:${Math.random().toString(36).slice(2, 12)}`, title: 'Trip plan', body: 'Done.', ...extra });
  const subtitle = (extra) => notificationFor(event(extra), preferences).payload.aps.alert.subtitle;
  assert.equal(subtitle({ profile: 'work', profile_name: 'Atlas' }), 'Atlas');
  assert.equal(subtitle({ profile: 'work' }), 'Work', 'an unnamed profile by its id capitalized, as in Conduit');
  assert.equal(subtitle({ profile: 'work', profile_name: 'work' }), 'Work', 'a name that is only the id too');
  assert.equal(subtitle({ profile: 'default' }), undefined, 'an unnamed default profile says nothing');
  assert.equal(notificationFor(validateEvent({ type: 'response.ready', event_id: 'ready:32345678', title: 'Atlas', body: 'Hi.', profile_name: 'Atlas' }), preferences)
    .payload.aps.alert.subtitle, undefined, 'a Bot Chat\'s title already names its bot');
  assert.equal(notificationFor(validateEvent({ type: 'response.ready', event_id: 'ready:42345678', title: 'Scout', body: 'Hi.', profile: 'scout' }), preferences)
    .payload.aps.alert.subtitle, undefined, 'nor an unnamed bot\'s, which the plugin titles with its id capitalized');
});

// Gateway session keys built by Hermes' build_session_key carry whatever
// the platform's ids hold: Matrix rooms and users (`!room:server`,
// `@user:server`), WhatsApp group JIDs (`…@g.us`), a profile named `main`
// (`agent:main~`). They travel whole; only a key with a control character or
// over SESSION_KEY_MAX_BYTES is dropped, never cut.
const gatewaySessionKeys = [
  'agent:main:matrix:group:!AbCdEf:matrix.org:@bob:matrix.org',
  'agent:main:whatsapp:group:120363012345678901@g.us:15551234567',
  'agent:main~:telegram:dm:12345',
  'agent:main:signal:dm:+15551234567',
  `agent:main:api:dm:${'k'.repeat(400)}`,
  'agent:main:matrix:dm:@zoë:matrix.org',
];

test('a plaintext approval keeps its gateway session key whole in the push', () => {
  for (const key of gatewaySessionKeys) {
    const event = validateEvent({
      type: 'approval.needed',
      event_id: 'approval:12345678',
      session_id: key,
      decision: { kind: 'approval', session_key: key, description: 'Run rm -rf build?', choices: ['once', 'deny'] },
    });
    const { payload } = notificationFor(event, preferences, { id: 'gw-1' });
    assert.equal(payload.conduit.session_id, key, key);
    assert.equal(payload.body.conduit.session_id, key, key);
    assert.equal(payload.body.conduit.decision?.session_key, key, key);
  }
});

test('a session key over the byte limit or with a control character is dropped, never cut', () => {
  for (const key of ['k'.repeat(SESSION_KEY_MAX_BYTES + 1), 'é'.repeat(SESSION_KEY_MAX_BYTES / 2 + 1), 'agent:main\n:x', 'a\u0000b', 'a\u007fb', '\ud800', '']) {
    const event = validateEvent({
      type: 'approval.needed',
      event_id: 'approval:12345678',
      session_id: key,
      decision: { kind: 'approval', session_key: key, description: 'Run rm -rf build?', choices: ['once', 'deny'] },
    });
    assert.equal(event.sessionId, undefined, JSON.stringify(key));
    assert.equal(event.decision, undefined, JSON.stringify(key));
  }
  const atLimit = 'k'.repeat(SESSION_KEY_MAX_BYTES);
  assert.equal(validateEvent({ type: 'response.ready', event_id: 'response:12345678', session_id: atLimit }).sessionId, atLimit);
});

test('notificationFor embeds every batch question in the rich body payload', () => {
  const event = {
    type: 'input.needed',
    sessionId: 'sess-1',
    profile: 'default',
    title: 'Input needed',
    body: 'Which environment?',
    decision: {
      kind: 'clarify',
      request_id: 'conduit-push-batch-e2e',
      question: 'Which environment?',
      choices: ['staging', 'prod'],
      questions: [
        { qid: 'q0', question: 'Which environment?', choices: ['staging', 'prod'], multi_select: false },
        { qid: 'q1', question: 'Which tests?', choices: ['unit', 'ui'], multi_select: true },
      ],
    },
  };
  const preferences = { enabled: true, show_previews: true, decision_cards: true };
  const { payload } = notificationFor(event, preferences);
  // The rich body payload — exactly what APNs delivers to the device —
  // carries the FULL batch; the top-level copy stays a routing stub.
  assert.equal(payload.body.conduit.decision.questions.length, 2);
  assert.deepEqual(payload.body.conduit.decision.questions.map((question) => question.qid), ['q0', 'q1']);
  assert.equal(payload.body.conduit.decision.questions[1].multi_select, true);
  assert.equal(payload.conduit.decision, undefined);
});

test('notificationFor strips an oversized batch decision so the card cannot exceed APNs limits', () => {
  // A VALID protocol-max batch (8x8, maximal text): the answerable-card
  // capacity is bounded by the APNs payload budget, not by the 8x8
  // protocol ceiling. The degradation is ALL-OR-NOTHING — the serialized
  // push must never carry a partial questions[] (Hermes is still waiting
  // on every qid, so a truncated card would collect answers for a batch
  // that can never complete) — and the plain banner still ships.
  const event = {
    type: 'input.needed',
    sessionId: 'sess-1',
    profile: 'default',
    decision: {
      kind: 'clarify',
      request_id: 'conduit-push-huge',
      question: 'Huge?',
      questions: Array.from({ length: 8 }, (_, i) => ({
        qid: `q${i}`,
        question: 'x'.repeat(500),
        choices: Array.from({ length: 8 }, (_, j) => 'y'.repeat(80)),
        multi_select: false,
      })),
    },
  };
  const preferences = { enabled: true, show_previews: true, decision_cards: true };
  const { payload } = notificationFor(event, preferences);
  // No decision in EITHER copy, and no partial questions anywhere.
  assert.equal(payload.conduit.decision, undefined, 'the size guard must strip the decision');
  assert.equal(payload.body.conduit.decision, undefined, 'the body copy must not carry a partial card either');
  assert.equal(JSON.stringify(payload).includes('"questions"'), false, 'no partial question list may survive anywhere in the payload');
  assert.equal(JSON.stringify(payload).includes('conduit-push-huge'), false, 'no answerable card fragments may survive');
  // The plain input.needed banner still ships alongside the stripped card.
  assert.equal(payload.aps.alert.title, 'Input needed');
  assert.equal(typeof payload.aps.alert.body, 'string');
  // The stripped payload must fit under the same 3800-byte guard that
  // triggered the strip (with the guard headroom to 4096 for transport).
  assert.ok(Buffer.byteLength(JSON.stringify(payload)) <= 3800, 'stripped payload must fit under the guard threshold');
});

test('validateDecision preserves a sanitized batch and deduplicates identities', () => {
  const decision = validateDecision({
    kind: 'clarify',
    request_id: 'conduit-push-dedupe',
    question: 'summary',
    questions: [
      { qid: 'q0', question: 'First', choices: ['a', 'a', 'b'], multi_select: false },
      { qid: 'q0', question: 'Duplicate qid dropped' },
      { qid: '__proto__', question: 'Prototype qid dropped' },
      { qid: 'q1', question: 'Second', choices: [], multi_select: 'yes' },
    ],
  }, 'input.needed');
  assert.deepEqual(decision.questions.map((question) => question.qid), ['q0', 'q1']);
  assert.deepEqual(decision.questions[0].choices, ['a', 'b'], 'duplicate choice values collapse');
  assert.equal(decision.questions[1].multi_select, false, 'non-boolean multi_select never coerces to true');
});

test('a representative multi-question batch fits the budget with a single structured copy', () => {
  // 3 questions x ~200-char text x 4 choices: comfortably deliverable now
  // that the decision is serialized once, and it carries every qid.
  const event = {
    eventId: 'input:midsize0001',
    type: 'input.needed',
    sessionId: 'sess-midsize',
    profile: 'default',
    decision: {
      kind: 'clarify',
      request_id: 'conduit-push-midsize',
      question: 'Implementation plan?',
      questions: [0, 1, 2].map((index) => ({
        qid: `q${index}`,
        question: `Describe step ${index} of the rollout, including which services are affected, the expected downtime, and how a rollback would be performed if the step fails validation.` + ' Detail '.repeat(index + 1),
        choices: [
          `Proceed with step ${index} during the maintenance window`,
          `Delay step ${index} until the follow-up release ships`,
          `Ask the platform team to review step ${index} first`,
          `Skip step ${index} entirely for this iteration`,
        ],
        multi_select: index === 2,
      })),
    },
  };
  const preferences = { enabled: true, show_previews: true, decision_cards: true };
  const { payload } = notificationFor(event, preferences);
  const size = Buffer.byteLength(JSON.stringify(payload));
  assert.equal(
    payload.body.conduit.decision.questions.length,
    3,
    'the full batch must reach the device payload',
  );
  assert.equal(payload.conduit.decision, undefined, 'top-level stays a routing stub');
  assert.ok(
    size <= 3800,
    `a representative 3-question batch must fit the guard: ${size} bytes`,
  );
});

// ── Dashboard identity in outgoing payloads (#148) ───────────────────────
// The outgoing dashboard_id comes from the AUTHENTICATED gateway record
// (bound at pairing/claim time) — never from the event body, which plugins
// must not be able to author.

test('notificationFor stamps dashboard_id from the authenticated gateway into both routing copies', () => {
  const event = { eventId: 'response:12345678', type: 'response.ready', sessionId: 'sess-1', profile: 'default' };
  const gateway = { id: 'gw-1', name: 'Mac gateway', dashboardId: '0f5c8a34-1b2d-4e5f-8a9b-0c1d2e3f4a5b' };
  const { payload } = notificationFor(event, preferences, gateway);
  assert.equal(payload.conduit.dashboard_id, gateway.dashboardId);
  assert.equal(payload.body.conduit.dashboard_id, gateway.dashboardId);
});

test('notificationFor omits dashboard_id for pre-dashboard gateways and absent gateway', () => {
  const event = { eventId: 'response:12345678', type: 'response.ready', sessionId: 'sess-1', profile: 'default' };
  const legacy = notificationFor(event, preferences, { id: 'gw-1', name: 'legacy' });
  assert.equal(legacy.payload.conduit.dashboard_id, undefined);
  assert.equal(legacy.payload.body.conduit.dashboard_id, undefined);
  const noGateway = notificationFor(event, preferences);
  assert.equal(noGateway.payload.conduit.dashboard_id, undefined);
  // Wire shape is unchanged for legacy payloads: no key at all, not null.
  assert.equal('dashboard_id' in noGateway.payload.conduit, false);
});

test('validateEvent drops a plugin-supplied dashboard_id: the event body is never a trust source', () => {
  const validated = validateEvent({
    type: 'response.ready',
    event_id: 'response:12345678',
    session_id: 'sess-1',
    dashboard_id: '99999999-9999-4999-8999-999999999999',
  });
  assert.equal(validated.dashboard_id, undefined);
  // The event object carries only the whitelisted fields.
  assert.equal('dashboard_id' in validated, false);
});

// ── Push collapse / thread isolation across dashboards (#review round 2) ─
// One installation, two gateways bound to two dashboards, both using
// profile "default" and session "default": their notifications must never
// coalesce or share a Notification Center thread, while repeated events
// from the SAME gateway/session keep existing collapse semantics and stay
// within APNs' 64-byte collapse-id cap.

const gatewayA = { id: 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', name: 'A', dashboardId: '0f5c8a34-1b2d-4e5f-8a9b-0c1d2e3f4a5b' };
const gatewayB = { id: 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb', name: 'B', dashboardId: '11111111-2222-4333-8444-555555555555' };

function sessionEvent(gateway, sessionId, suffix) {
  return {
    event: {
      eventId: `response:${suffix}`,
      type: 'response.ready',
      sessionId,
      profile: 'default',
    },
    gateway,
  };
}

test('identical sessions on different dashboards never coalesce or share a thread', () => {
  const a = notificationFor(sessionEvent(gatewayA, 'default', 'e1').event, preferences, sessionEvent(gatewayA, 'default', 'e1').gateway);
  const b = notificationFor(sessionEvent(gatewayB, 'default', 'e2').event, preferences, sessionEvent(gatewayB, 'default', 'e2').gateway);
  assert.notEqual(a.collapseId, b.collapseId, 'A/default and B/default must never coalesce');
  assert.notEqual(a.payload.aps['thread-id'], b.payload.aps['thread-id'], 'A/default and B/default must never share a thread');
  // Both routing copies carry the authenticated gateway's discriminator.
  assert.equal(a.payload.conduit.gateway_id, gatewayA.id);
  assert.equal(b.payload.conduit.gateway_id, gatewayB.id);
});

test('repeated events for the SAME gateway/session keep existing collapse semantics', () => {
  const first = notificationFor(sessionEvent(gatewayA, 'default', 'e1').event, preferences, sessionEvent(gatewayA, 'default', 'e1').gateway);
  const repeat = notificationFor(sessionEvent(gatewayA, 'default', 'e1').event, preferences, sessionEvent(gatewayA, 'default', 'e1').gateway);
  const sameSessionOtherType = notificationFor(
    { eventId: 'approval:1', type: 'approval.needed', sessionId: 'default', profile: 'default' },
    preferences,
    gatewayA,
  );
  assert.equal(first.collapseId, repeat.collapseId, 'identical scope collapses identically');
  assert.equal(first.payload.aps['thread-id'], repeat.payload.aps['thread-id']);
  // Cross-type same-session events share the thread but not the collapse key.
  assert.equal(first.payload.aps['thread-id'], sameSessionOtherType.payload.aps['thread-id']);
  assert.notEqual(first.collapseId, sameSessionOtherType.collapseId);
});

test('scoped collapse ids stay within the APNs 64-byte limit', () => {
  const longSession = 'x'.repeat(200);
  const { collapseId } = notificationFor(
    { eventId: 'response:1', type: 'background_task.finished', sessionId: longSession, profile: 'default' },
    preferences,
    gatewayA,
  );
  assert.ok(Buffer.byteLength(collapseId) <= 64, `collapse id must fit APNs cap, got ${Buffer.byteLength(collapseId)} bytes`);
  assert.match(collapseId, /^done:[0-9a-f]{16}$/);
});

test('a reply, a failed turn and a finished task share one slot per chat; an approval keeps its own (#1579)', () => {
  const kinds = ['response.ready', 'turn.failed', 'background_task.finished'].map((type, n) => notificationFor(
    { eventId: `x:${n}0000000`, type, sessionId: 'chat-1', profile: 'default' }, preferences, gatewayA));
  assert.equal(new Set(kinds.map((push) => push.collapseId)).size, 1);
  const approval = notificationFor({ eventId: 'approval:1', type: 'approval.needed', sessionId: 'chat-1' }, preferences, gatewayA);
  assert.notEqual(approval.collapseId, kinds[0].collapseId);
  assert.equal(approval.payload.aps['thread-id'], kinds[0].payload.aps['thread-id']);
});

test('an approval names the session its tap opens beside the key it is answered by (issue 2076)', () => {
  const base = { type: 'approval.needed', event_id: 'approval:cmp00001', session_id: 'agent:main:local:dm:local-1' };
  const sent = (extra) => notificationFor(validateEvent({ ...base, ...extra }), preferences).payload;
  const { body, conduit } = sent({ stored_session_id: 'local-1' });
  for (const routing of [body.conduit, conduit]) {
    assert.equal(routing.session_id, base.session_id);
    assert.equal(routing.stored_session_id, 'local-1');
  }
  assert.equal('stored_session_id' in sent({}).body.conduit, false);
  assert.equal('stored_session_id' in sent({ stored_session_id: 'a\nb' }).body.conduit, false);
});

test('a slot threads and replaces in place of the chat: each run of a job replaces the last (#1579)', () => {
  const slot = '0123456789abcdef';
  const runs = ['cron_daily_20261030_120000', 'cron_daily_20261031_120000'].map((sessionId, n) => notificationFor(
    validateEvent({ type: 'response.ready', event_id: `response:run${n}0000`, session_id: sessionId, slot }), preferences, gatewayA));
  assert.equal(runs[0].collapseId, runs[1].collapseId);
  assert.equal(runs[0].payload.aps['thread-id'], runs[1].payload.aps['thread-id']);
  assert.equal(runs[1].payload.conduit.session_id, 'cron_daily_20261031_120000', 'a tap opens the newest run');
  const chat = notificationFor(validateEvent({ type: 'response.ready', event_id: 'response:chat0000', session_id: 'cron_daily_20261031_120000' }), preferences, gatewayA);
  assert.notEqual(chat.collapseId, runs[0].collapseId);
  assert.notEqual(notificationFor(validateEvent({ type: 'response.ready', event_id: 'response:other000', session_id: 's', slot }), preferences, gatewayB).collapseId,
    runs[0].collapseId, 'another gateway never shares the slot');
  assert.equal('slot' in validateEvent({ type: 'approval.needed', event_id: 'approval:slot0000', session_id: 's', slot }), false);
  assert.equal('slot' in validateEvent({ type: 'response.ready', event_id: 'response:bad00000', session_id: 's', slot: 'report' }), false);
});

test('a compressed chat\'s pushes thread and replace by its first session (hermes-conduit#3607)', () => {
  const before = notificationFor(validateEvent({ type: 'response.ready', event_id: 'response:cmp00000', session_id: 's0' }), preferences, gatewayA);
  const after = notificationFor(validateEvent({ type: 'response.ready', event_id: 'response:cmp00001', session_id: 's1', chat: 's0' }), preferences, gatewayA);
  assert.equal(before.collapseId, after.collapseId);
  assert.equal(before.payload.aps['thread-id'], after.payload.aps['thread-id']);
  assert.equal(after.payload.conduit.session_id, 's1', 'a tap opens the chat where it is now');
  assert.equal('chat' in validateEvent({ type: 'response.ready', event_id: 'response:cmp00002', chat: 's0' }), false);
});

test('a passive reply makes no sound, whatever the preferences (#1579)', () => {
  const loud = { ...preferences, completion_sound: true };
  const quiet = notificationFor(validateEvent({ type: 'response.ready', event_id: 'response:quiet000', session_id: 's', level: 'passive' }), loud, gatewayA);
  assert.equal(quiet.payload.aps['interruption-level'], 'passive');
  assert.equal('sound' in quiet.payload.aps, false);
  const ringing = notificationFor(validateEvent({ type: 'response.ready', event_id: 'response:loud0000', session_id: 's' }), loud, gatewayA);
  assert.equal(ringing.payload.aps.sound, 'default');
});

test('a plugin-supplied gateway_id in the event body is dropped and can never rebind routing', () => {
  const validated = validateEvent({
    type: 'response.ready',
    event_id: 'response:gwspoof001',
    session_id: 'sess-1',
    gateway_id: 'evil-identity',
  });
  assert.equal('gateway_id' in validated, false, 'the event body is never a trust source for gateway_id');
  // The outgoing payload's discriminator comes from the AUTHENTICATED record.
  const { payload } = notificationFor(
    { eventId: 'response:gwspoof001', type: 'response.ready', sessionId: 'sess-1', profile: 'default' },
    preferences,
    gatewayA,
  );
  assert.equal(payload.conduit.gateway_id, gatewayA.id);
});

test('no-session collapse ids are gateway-scoped: identical event ids differ per gateway', () => {
  const event = { eventId: 'cron:run-42', type: 'background_task.finished' };
  const a = notificationFor(event, preferences, gatewayA);
  const b = notificationFor(event, preferences, gatewayB);
  // Same gateway + same event → deterministic (collapsible as before).
  assert.equal(a.collapseId, notificationFor(event, preferences, gatewayA).collapseId);
  // Cross-gateway same event_id → different collapse ids.
  assert.notEqual(a.collapseId, b.collapseId);
  // Bounded and token-shaped.
  assert.ok(Buffer.byteLength(a.collapseId) <= 64);
  assert.match(a.collapseId, /^background_task\.finished:[0-9a-f]{16}$/, 'no session: by event id, its own type');
  // Thread differs too.
  assert.notEqual(a.payload.aps['thread-id'], b.payload.aps['thread-id']);
});

test('gateway-less direct callers keep the legacy collapse/thread shapes', () => {
  const withSession = notificationFor(
    { eventId: 'response:legacy01', type: 'response.ready', sessionId: 'sess-legacy', profile: 'default' },
    preferences,
  );
  assert.equal(withSession.collapseId, 'done:sess-legacy');
  assert.equal(withSession.payload.aps['thread-id'], 'sess-legacy');
  assert.equal(withSession.threadId, 'sess-legacy');

  const noSession = notificationFor(
    { eventId: 'cron:run-42', type: 'background_task.finished' },
    preferences,
  );
  assert.equal(noSession.collapseId, 'cron:run-42');
  assert.equal(noSession.payload.aps['thread-id'], 'hermes');
  assert.equal(noSession.threadId, 'hermes');
});

test('approval and clarify pushes chime by default; attention_sound opts out; completion keeps its own toggle', () => {
  const base = { eventId: 'e:12345678', sessionId: 'sess-1', profile: 'default' };
  const sound = (type, prefs) => notificationFor({ ...base, type }, prefs).payload.aps.sound;
  // Legacy stored preferences (no attention_sound key) default to sound on.
  assert.equal(sound('approval.needed', { completion_sound: false }), 'default');
  assert.equal(sound('input.needed', { completion_sound: false }), 'default');
  assert.equal(sound('approval.needed', { attention_sound: true }), 'default');
  assert.equal(sound('approval.needed', { attention_sound: false, completion_sound: true }), undefined);
  assert.equal(sound('input.needed', { attention_sound: false, completion_sound: true }), undefined);
  // Completion sound is unchanged and independent of attention_sound.
  assert.equal(sound('response.ready', { completion_sound: true, attention_sound: false }), 'default');
  assert.equal(sound('response.ready', { completion_sound: false, attention_sound: true }), undefined);
  assert.equal(sound('turn.failed', { completion_sound: true, attention_sound: true }), undefined);
});

test('normalizePreferences defaults attention_sound on and keeps an explicit opt-out', () => {
  assert.equal(normalizePreferences({}).attention_sound, true);
  assert.equal(normalizePreferences({ attention_sound: false }).attention_sound, false);
});

test('a push that makes a sound plays the one picked in Conduit, sealed or not, and never makes one that would be silent', () => {
  const base = { eventId: 'e:12345678', sessionId: 'sess-1', profile: 'default' };
  const sound = (event, prefs) => notificationFor({ ...base, ...event }, normalizePreferences(prefs)).payload.aps.sound;
  assert.equal(sound({ type: 'response.ready' }, {}), 'default', "iOS's own until one is picked");
  assert.equal(sound({ type: 'response.ready' }, { notification_sound: 'lantern' }), 'notification-lantern.wav');
  assert.equal(sound({ type: 'approval.needed' }, { notification_sound: 'orbit' }), 'notification-orbit.wav');
  assert.equal(sound({ type: 'response.ready' }, { notification_sound: 'lantern', completion_sound: false }), undefined,
    'the pick changes which sound, never whether');
  assert.equal(sound({ type: 'response.ready', level: 'passive' }, { notification_sound: 'lantern' }), undefined);
  assert.equal(sound({ type: 'input.needed', e2e: { ...envelope } }, { notification_sound: 'chime' }), 'notification-chime.wav');
  // A name Conduit doesn't ship, or a path, is never stored.
  assert.equal(normalizePreferences({ notification_sound: '../../evil' }).notification_sound, 'default');
  assert.equal(normalizePreferences({ notification_sound: true }).notification_sound, 'default');
  assert.equal(normalizePreferences({ notification_sound: 'signal' }).notification_sound, 'signal');
});

test('normalizePreferences treats null as the default preference object', () => {
  assert.deepEqual(normalizePreferences(null), normalizePreferences());
});

// ── End-to-end encrypted events (#431) ─────────────────────────────────

const envelope = {
  v: 1,
  kid: '0123456789abcdef0123456789abcdef',
  msg: 'input:0123456789abcdef0123456789abcdef',
  iat: Math.floor(Date.now() / 1000),
  tok: '0123456789abcdef',
  z: 1,
  req: 'conduit-push-abc123def456',
  n: 'AAAAAAAAAAAAAAAA',
  ct: 'A'.repeat(400),
};

function encryptedEvent(overrides = {}) {
  return {
    type: 'input.needed',
    event_id: envelope.msg,
    e2e: { ...envelope },
    clarify: { request_id: envelope.req, qids: ['q0', 'q1'], card: true },
    // Plaintext content beside an envelope is never forwarded.
    title: 'Secret title',
    body: 'Secret body',
    session_id: 'sess-secret',
    profile: 'secret-profile',
    decision: clarifyDecision,
    ...overrides,
  };
}

test('validateEvent keeps an envelope and drops every plaintext content field', () => {
  const event = validateEvent(encryptedEvent());
  assert.deepEqual(event.e2e, envelope);
  assert.deepEqual(event.clarify, { request_id: envelope.req, qids: ['q0', 'q1'], card: true });
  for (const field of ['title', 'body', 'sessionId', 'profile', 'gateway', 'decision']) {
    assert.equal(event[field], undefined, field);
  }
});

test('validateEvent rejects malformed envelopes instead of falling back to plaintext', () => {
  const broken = [
    { v: 2 },
    { kid: 'ABC' },
    { msg: 'input:other0000000000' },
    { iat: 1.5 },
    { iat: Math.floor(Date.now() / 1000) - 26 * 60 * 60 },
    { tok: 'zz' },
    { z: 2 },
    { req: 'x' },
    { n: 'short' },
    { ct: 'A'.repeat(2601) },
    { ct: 'not base64url!' },
  ];
  for (const patch of broken) {
    assert.throws(() => validateEvent(encryptedEvent({ e2e: { ...envelope, ...patch } })), /invalid_e2e/, JSON.stringify(patch));
  }
  // The parked request id must be the one the ciphertext is bound to.
  assert.throws(
    () => validateEvent(encryptedEvent({ clarify: { request_id: 'conduit-push-000000000000', qids: [] } })),
    /invalid_e2e/,
  );
});

test('validateEnvelope takes an envelope up to the phone\'s hour ahead and names a later one', () => {
  // Conduit's NotificationE2E.maxClockSkew: the phone shows anything further
  // ahead as the generic banner, so the relay never forwards one (#524).
  assert.equal(E2E_MAX_FUTURE_S, 60 * 60);
  const now = 1_800_000_000;
  const at = (iat) => () => validateEnvelope({ ...envelope, iat }, envelope.msg, now);
  assert.equal(at(now + E2E_MAX_FUTURE_S)().iat, now + E2E_MAX_FUTURE_S);
  assert.throws(at(now + E2E_MAX_FUTURE_S + 1), /e2e_clock_ahead/);
  assert.throws(at(now + 3 * 60 * 60), /e2e_clock_ahead/);
  // The age keeps its extra hour over the phone's day.
  assert.equal(at(now - E2E_MAX_AGE_S)().iat, now - E2E_MAX_AGE_S);
  assert.throws(at(now - E2E_MAX_AGE_S - 1), /invalid_e2e/);
  // A malformed envelope stays invalid_e2e whatever its date.
  assert.throws(() => validateEnvelope({ ...envelope, iat: now + 3 * 60 * 60, kid: 'ABC' }, envelope.msg, now), /invalid_e2e/);
});

test('notificationFor sends the generic alert, mutable-content and the untouched envelope', () => {
  const event = validateEvent(encryptedEvent());
  const { payload, collapseId, threadId } = notificationFor(event, { show_previews: true, attention_sound: true }, { id: 'gw-1', dashboardId: '0f5c8a34-1b2d-4e5f-8a9b-0c1d2e3f4a5b' });
  assert.deepEqual(payload.aps.alert, { title: 'Input needed', body: 'Hermes needs your response before it can continue.' });
  assert.equal(payload.aps['mutable-content'], 1);
  assert.equal(payload.aps.sound, 'default');
  assert.deepEqual(payload.conduit_e2e, envelope);
  assert.deepEqual(payload.conduit, { type: 'input.needed', e2e: 1, gateway_id: 'gw-1', dashboard_id: '0f5c8a34-1b2d-4e5f-8a9b-0c1d2e3f4a5b' });
  assert.deepEqual(payload.body.conduit, payload.conduit);
  assert.equal(collapseId, `input.needed:${threadId}`);
  assert.notEqual(threadId, envelope.tok, 'the thread token is scoped by gateway');
  for (const secret of ['Secret', 'sess-secret', 'secret-profile', 'Which color?']) {
    assert.ok(!JSON.stringify(payload).includes(secret), secret);
  }
});

test('an envelope that would overflow APNs is dropped, never truncated', () => {
  const event = validateEvent(encryptedEvent({ e2e: { ...envelope, ct: 'A'.repeat(2600) }, event_id: envelope.msg }));
  // Push the payload over the cap with a long dashboard binding stand-in.
  const { payload } = notificationFor(event, {}, { id: 'g'.repeat(1400) });
  assert.equal(payload.conduit_e2e, undefined);
  assert.equal(payload.aps['mutable-content'], undefined);
  assert.equal(payload.aps.alert.title, 'Input needed');
});

// ── Hermes calls you (#449) ──────────────────────────────────────────────

const callBody = {
  type: 'call.requested',
  event_id: 'call:0123456789abcdef01234567',
  session_id: 'st-1',
  profile: 'default',
  title: 'Hermes wants to talk',
  body: '“Check the server” finished.',
  call: { id: '0123456789abcdef01234567', kind: 'done', title: 'Check the server', session_ids: ['rt-1', 'st-1'] },
};

test('validateEvent accepts a call request and keeps its job', () => {
  const event = validateEvent(callBody);
  assert.equal(event.type, 'call.requested');
  assert.deepEqual(event.call, { id: '0123456789abcdef01234567', kind: 'done', title: 'Check the server', session_ids: ['rt-1', 'st-1'] });
});

test('validateEvent bounds the call and drops a malformed one', () => {
  const bounded = validateEvent({ ...callBody, call: { ...callBody.call, title: undefined, session_ids: ['a', 'a', 'b', 'c', 'd', 'e'] } });
  assert.deepEqual(bounded.call, { id: callBody.call.id, kind: 'done', session_ids: ['a', 'b', 'c', 'd'] });
  for (const call of [null, [], { ...callBody.call, kind: 'maybe' }, { ...callBody.call, id: 'short' }, { ...callBody.call, id: 'has space here' }, { ...callBody.call, session_ids: [] }, { ...callBody.call, session_ids: 'rt-1' },
    { ...callBody.call, session_ids: ['bad\nid'] }, { ...callBody.call, session_ids: ['a', 'bad\nid'] }, { ...callBody.call, session_ids: ['a', 'x'.repeat(SESSION_KEY_MAX_BYTES + 1)] }, { ...callBody.call, session_ids: ['a', 7] }]) {
    assert.equal(validateEvent({ ...callBody, call }).call, undefined, JSON.stringify(call));
  }
  // Only a call request carries a call.
  assert.equal(validateEvent({ ...callBody, type: 'response.ready' }).call, undefined);
});

test("a call request keeps a scheduled run's mark, and only a true one (hermes-conduit issue 4376)", () => {
  assert.equal(validateEvent({ ...callBody, call: { ...callBody.call, scheduled: true } }).call.scheduled, true);
  assert.equal(validateEvent({ ...callBody, call: { ...callBody.call, scheduled: 'yes' } }).call.scheduled, undefined);
  assert.equal(validateEvent(callBody).call.scheduled, undefined);
});

test('a call request keeps gateway session keys whole', () => {
  const event = validateEvent({ ...callBody, call: { ...callBody.call, session_ids: gatewaySessionKeys.slice(0, 4) } });
  assert.deepEqual(event.call.session_ids, gatewaySessionKeys.slice(0, 4));
});

test('a call request rings with the call category, its job and the generic copy when previews are off', () => {
  const { payload } = notificationFor(validateEvent(callBody), { show_previews: false }, { id: 'gw-1' });
  assert.equal(payload.aps.category, 'HERMES_CALL');
  assert.equal(payload.aps.sound, 'default');
  assert.equal(payload.aps.alert.title, 'Hermes wants to talk');
  assert.match(payload.aps.alert.body, /^Tap to talk to Hermes\./);
  assert.ok(!payload.aps.alert.body.includes('Check the server'));
  const { title: _title, ...untitled } = validateEvent(callBody).call;
  assert.deepEqual(payload.body.conduit.call, untitled, 'the job title stays home with previews off');
  assert.ok(!JSON.stringify(payload).includes('Check the server'));
  assert.equal(payload.conduit.call, undefined, 'the top-level copy stays routing-only');
  const silenced = notificationFor(validateEvent(callBody), { attention_sound: false }, { id: 'gw-1' });
  assert.equal(silenced.payload.aps.sound, undefined);
});

test('a call names the bot that calls, with previews off too (issue 2540)', () => {
  const named = validateEvent({ ...callBody, profile_name: 'Cortana', title: 'Cortana wants to talk' });
  const { payload } = notificationFor(named, { show_previews: false }, { id: 'gw-1' });
  assert.equal(payload.aps.alert.title, 'Cortana wants to talk');
  assert.match(payload.aps.alert.body, /^Tap to talk to Cortana\.\nSession: /, 'the profile line would only say it again');
  const scout = notificationFor(validateEvent({ ...callBody, profile: 'scout' }), { show_previews: false }, { id: 'gw-1' }).payload;
  assert.equal(scout.aps.alert.title, 'Scout wants to talk', 'a bot with no name by its profile, as Conduit shows it');
  const full = notificationFor(named, { show_previews: true }, { id: 'gw-1' }).payload;
  assert.deepEqual(full.aps.alert, { title: 'Cortana wants to talk', body: '“Check the server” finished.' }, 'no subtitle saying it again');
  const older = notificationFor(validateEvent({ ...callBody, profile_name: 'Cortana' }), { show_previews: true }, { id: 'gw-1' }).payload;
  assert.equal(older.aps.alert.subtitle, 'Cortana', "an older plugin's Hermes title keeps the subtitle");
  const change = notificationFor(validateEvent({ ...phoneBody, profile_name: 'Cortana' }), {}, { id: 'gw-1' }).payload;
  assert.equal(change.aps.alert.title, 'Cortana has a change for you');
  assert.doesNotMatch(change.aps.alert.body, /Profile:/, 'a title that names the bot drops the profile line too');
  const done = notificationFor(validateEvent({ ...callBody, type: 'background_task.finished', profile_name: 'Cortana' }), { show_previews: false }, { id: 'gw-1' }).payload;
  assert.match(done.aps.alert.body, /Profile: Cortana/, 'copy that names no bot keeps the profile line');
});

test('a call request with previews on shows the plugin copy; other pushes get no call category', () => {
  const { payload } = notificationFor(validateEvent(callBody), { show_previews: true }, { id: 'gw-1' });
  assert.deepEqual(payload.aps.alert, { title: 'Hermes wants to talk', body: '“Check the server” finished.' });
  assert.deepEqual(payload.body.conduit.call, validateEvent(callBody).call);
  const failed = notificationFor(validateEvent({ ...callBody, type: 'turn.failed' }), { show_previews: true }, { id: 'gw-1' });
  assert.equal(failed.payload.aps.category, undefined);
});

test("a chat's reply offers Reply outside rooms and says up to 1000 characters, 500 when the payload is too big", () => {
  const readyBody = { ...callBody, type: 'response.ready', call: undefined };
  const ready = notificationFor(validateEvent(readyBody), { show_previews: true }, { id: 'gw-1' }).payload;
  assert.equal(ready.aps.category, 'CHAT_REPLY');
  assert.equal(ready.aps['content-available'], 1);
  const sealed = notificationFor(validateEvent(encryptedEvent({ type: 'response.ready' })), {}, { id: 'gw-1' }).payload;
  assert.equal(sealed.aps['content-available'], 1);
  assert.equal(sealed.aps['mutable-content'], 1);
  const inRoom = notificationFor({ ...validateEvent(readyBody), room: { id: 'conduit-1' } }, { show_previews: true }, { id: 'gw-1' }).payload;
  assert.equal(inRoom.aps.category, undefined);
  const long = notificationFor(validateEvent({ ...readyBody, body: 'word '.repeat(400) }), { show_previews: true }, { id: 'gw-1' }).payload;
  assert.equal(long.aps.alert.body.length, 1000);
  // Counted in characters, as the plugin counts: 1,000 emoji pass whole, then the payload's bound cuts them to 500.
  const wide = notificationFor(validateEvent({ ...readyBody, body: '😀'.repeat(1200) }), { show_previews: true }, { id: 'gw-1' }).payload;
  assert.equal([...wide.aps.alert.body].length, 500);
  assert.ok(Buffer.byteLength(JSON.stringify(wide)) <= 3800);
  const cjk = notificationFor(validateEvent({ ...readyBody, body: '字'.repeat(1000) }), { show_previews: true }, { id: 'gw-1' }).payload;
  assert.equal([...cjk.aps.alert.body].length, 1000, 'a 1,000-character CJK reply fits whole');
  assert.ok(Buffer.byteLength(JSON.stringify(cjk)) <= 3800);
  // Beside the longest session id the cut body still fits.
  const key = 'k'.repeat(512);
  const widest = notificationFor(validateEvent({ ...readyBody, session_id: key, body: '😀'.repeat(1000) }), { show_previews: true }, { id: 'gw-1' }).payload;
  assert.ok(Buffer.byteLength(JSON.stringify(widest)) <= 3800);
  // Wide names beside it too: past the bound even cut, the reply says the generic line.
  const crowded = notificationFor(validateEvent({ ...readyBody, session_id: key, body: '😀'.repeat(1000),
    profile_name: '字'.repeat(200), place: '字'.repeat(200), session_title: '字'.repeat(200) }),
  { show_previews: true }, { id: 'gw-1' }).payload;
  assert.ok(!crowded.aps.alert.body.includes('😀'));
  assert.match(crowded.aps.alert.body, /has finished responding/);
  assert.ok(Buffer.byteLength(JSON.stringify(crowded)) <= 3800);
});

test('call requests have their own preference, on by default', () => {
  assert.equal(normalizePreferences({}).call_requested, true);
  assert.equal(normalizePreferences({ call_requested: false }).call_requested, false);
});

test('an encrypted call request keeps the call category and seals its job', () => {
  const event = validateEvent({ ...callBody, event_id: envelope.msg, e2e: { ...envelope, req: '' } });
  assert.equal(event.call, undefined);
  const { payload } = notificationFor(event, {}, { id: 'gw-1' });
  assert.equal(payload.aps.category, 'HERMES_CALL');
  assert.equal(payload.aps['mutable-content'], 1);
  assert.deepEqual(payload.aps.alert, { title: 'Hermes wants to talk', body: 'Tap to talk to Hermes.' });
  assert.ok(!JSON.stringify(payload).includes('Check the server'));
});

test('a call can say why Hermes calls and be about an approval or a question', () => {
  const event = validateEvent({ ...callBody, call: { ...callBody.call, kind: 'approval', reason: `  Needs your OK\n${'x'.repeat(300)}` } });
  assert.equal(event.call.kind, 'approval');
  assert.equal(event.call.reason.length, 200);
  assert.ok(event.call.reason.startsWith('Needs your OK'));
  assert.equal(validateEvent({ ...callBody, call: { ...callBody.call, kind: 'question' } }).call.kind, 'question');
  const { payload } = notificationFor(event, { show_previews: false }, { id: 'gw-1' });
  assert.equal(payload.body.conduit.call.reason, undefined, 'the reason stays home with previews off, like the title');
  assert.ok(notificationFor(event, { show_previews: true }, { id: 'gw-1' }).payload.body.conduit.call.reason);
});

test('a call rings as a VoIP push: no alert, the voip topic, a day to reach an offline phone and when it was sent', () => {
  const push = callPushFor(validateEvent(callBody), { show_previews: true }, { id: 'gw-1' }, { topic: 'com.milim.relay', nowSeconds: 1_800_000_000 });
  assert.equal(push.pushType, 'voip');
  assert.equal(push.topic, 'com.milim.relay.voip');
  assert.equal(push.expiration, 1_800_086_400);
  assert.deepEqual(push.payload.aps, {}, 'nothing for iOS to show');
  assert.equal(push.payload.conduit.sent_at, 1_800_000_000);
  assert.equal(push.payload.body.conduit.sent_at, 1_800_000_000);
  assert.deepEqual(push.payload.body.conduit.call, validateEvent(callBody).call);
  assert.equal(push.payload.conduit.type, 'call.requested');
});

test('a call that rings the Watch too carries the shared ring beside sent_at', () => {
  const ring = { id: 'a'.repeat(22), token: 'b'.repeat(43) };
  const push = callPushFor(validateEvent(callBody), { show_previews: true }, { id: 'gw-1' }, { topic: 'com.milim.relay', ring, nowSeconds: 1_800_000_000 });
  assert.deepEqual(push.payload.conduit.ring, ring);
  assert.deepEqual(push.payload.body.conduit.ring, ring);
  const alone = callPushFor(validateEvent(callBody), { show_previews: true }, { id: 'gw-1' }, { topic: 'com.milim.relay', nowSeconds: 1_800_000_000 });
  assert.equal(alone.payload.conduit.ring, undefined, 'no Watch, no ring');
});

test('the other device hears how a ring was settled, briefly, and nothing else', () => {
  const ring = { id: 'a'.repeat(22), tokenHash: Buffer.alloc(32), settled: { by: 'phone', outcome: 'declined' } };
  const push = settlePushFor(ring, { topic: 'com.milim.relay', nowSeconds: 1_800_000_000 });
  assert.deepEqual(push, {
    payload: { aps: {}, conduit: { ring: { id: 'a'.repeat(22), settled: 'declined', by: 'phone' } } },
    pushType: 'voip',
    topic: 'com.milim.relay.voip',
    expiration: 1_800_000_060,
  });
});

test('a Watch answer takes its sealed start to the phone', () => {
  const ring = { id: 'a'.repeat(22), settled: { by: 'watch', outcome: 'answered' }, start: 'c'.repeat(200) };
  const push = settlePushFor(ring, { topic: 'com.milim.relay', nowSeconds: 1_800_000_000 });
  assert.deepEqual(push.payload.conduit.ring, { id: 'a'.repeat(22), settled: 'answered', by: 'watch', start: 'c'.repeat(200) });
});

test('an encrypted call rings with its envelope untouched', () => {
  const event = validateEvent({ ...callBody, event_id: envelope.msg, e2e: { ...envelope, req: '' } });
  const push = callPushFor(event, {}, { id: 'gw-1' }, { topic: 'com.milim.relay', nowSeconds: 1_800_000_000 });
  assert.deepEqual(push.payload.conduit_e2e, event.e2e);
  assert.equal(push.payload.conduit.e2e, 1);
  assert.deepEqual(push.payload.aps, {}, 'nothing for iOS to show');
  assert.ok(!JSON.stringify(push.payload).includes('Check the server'));
});

test('a call that would ring with no chat to open goes as the notification instead', () => {
  const valid = validateEvent({ ...callBody, event_id: envelope.msg, e2e: { ...envelope, req: '' } });
  const sealed = { ...valid, e2e: { ...valid.e2e, ct: 'A'.repeat(4000) } };
  assert.equal(callPushFor(sealed, {}, { id: 'gw-1' }, { topic: 'com.milim.relay' }), null, 'an envelope too big for APNs');
  const { call: _call, ...noCall } = validateEvent(callBody);
  assert.equal(callPushFor(noCall, { show_previews: true }, { id: 'gw-1' }, { topic: 'com.milim.relay' }), null);
});

// ── Calendar changes for the phone (phone.changes) ────────────────────

const phoneBody = {
  type: 'phone.changes',
  event_id: 'phone:ch_0123456789abcdef',
  profile: 'work',
  title: 'Hermes wants to add an event',
  body: 'Dentist · Fri 16 Oct 15:00',
};

test('a phone change is an alert unless it says background; any other mode is refused', () => {
  assert.equal(validateEvent(phoneBody).mode, 'alert');
  assert.equal(validateEvent({ ...phoneBody, mode: null }).mode, 'alert');
  assert.equal(validateEvent({ ...phoneBody, mode: 'background' }).mode, 'background');
  assert.throws(() => validateEvent({ ...phoneBody, mode: 'loud' }), (error) => error.status === 400 && error.message === 'invalid_mode');
  assert.equal(validateEvent({ ...callBody, mode: 'background' }).mode, undefined, 'mode belongs to phone changes only');
  const sealed = validateEvent({ ...phoneBody, mode: 'background', event_id: envelope.msg, e2e: { ...envelope, req: '' } });
  assert.equal(sealed.mode, 'background', 'mode stays readable beside the envelope');
  assert.equal(sealed.title, undefined);
});

test('a phone change that asks is a notification in its category, generic until previews are on', () => {
  const { payload } = notificationFor(validateEvent(phoneBody), {}, { id: 'gw-1' });
  assert.equal(payload.aps.category, 'PHONE_CHANGE');
  assert.equal(payload.aps.alert.title, 'Work has a change for you', 'from its bot (issue 2540)');
  assert.match(payload.aps.alert.body, /^Tap to review it in Conduit\./);
  assert.equal(payload.aps.sound, 'default', 'it waits on the user, so it chimes');
  assert.ok(!JSON.stringify(payload).includes('Dentist'));
  const shown = notificationFor(validateEvent(phoneBody), { show_previews: true }, { id: 'gw-1' }).payload;
  assert.deepEqual(shown.aps.alert, { title: 'Hermes wants to add an event', subtitle: 'Work', body: 'Dentist · Fri 16 Oct 15:00' });
});

test('a sealed phone change shows the fallback copy and keeps its category', () => {
  const event = validateEvent({ ...phoneBody, event_id: envelope.msg, e2e: { ...envelope, req: '' } });
  const { payload } = notificationFor(event, {}, { id: 'gw-1' });
  assert.deepEqual(payload.aps.alert, { title: 'Hermes has a change for you', body: 'Tap to review it in Conduit.' });
  assert.equal(payload.aps.category, 'PHONE_CHANGE');
  assert.equal(payload.aps['mutable-content'], 1);
  assert.deepEqual(payload.conduit_e2e, event.e2e);
});

test('a background phone change is a silent low-priority push with only routing', () => {
  const plain = phoneBackgroundPushFor(validateEvent({ ...phoneBody, mode: 'background' }), { id: 'gw-1', dashboardId: 'dash-1' }, { topic: 'com.milim.relay', nowSeconds: 1_800_000_000 });
  assert.equal(plain.pushType, 'background');
  assert.equal(plain.priority, 5);
  assert.equal(plain.topic, 'com.milim.relay');
  assert.equal(plain.expiration, 1_800_000_000 + 24 * 60 * 60);
  assert.deepEqual(plain.payload, { aps: { 'content-available': 1 }, conduit: { type: 'phone.changes', gateway_id: 'gw-1', dashboard_id: 'dash-1', profile: 'work' } });
  assert.ok(!JSON.stringify(plain.payload).includes('Dentist'), 'the change itself never rides the push');
  const event = validateEvent({ ...phoneBody, mode: 'background', event_id: envelope.msg, e2e: { ...envelope, req: '' } });
  const sealed = phoneBackgroundPushFor(event, { id: 'gw-1' }, { topic: 'com.milim.relay' });
  assert.deepEqual(sealed.payload.conduit, { type: 'phone.changes', gateway_id: 'gw-1' }, 'no profile beside an envelope');
  assert.deepEqual(sealed.payload.conduit_e2e, event.e2e);
  assert.equal(sealed.payload.aps.alert, undefined);
});

test('phone changes have their own preference, on by default', () => {
  assert.equal(normalizePreferences({}).phone_changes, true);
  assert.equal(normalizePreferences({ phone_changes: false }).phone_changes, false);
});

// ── Room invites from people you've linked (room.invite) ─────────────────

const roomInviteBody = {
  type: 'room.invite',
  event_id: 'room-invite:0123456789abcdef0123456789abcdef',
  title: 'Furina invited you to Zoo trip',
  body: 'Choose which of your agents join, or decline.',
  room: { link: 'Lk3x9QwZ2b1c', id: 'conduit-0123abcd', name: 'Zoo trip', from: 'Furina' },
};
const inviteCopy = { title: 'Room invite', body: "Someone you've linked with invited you to a room." };

test('validateEvent accepts a room invite and keeps its room', () => {
  const event = validateEvent(roomInviteBody);
  assert.equal(event.type, 'room.invite');
  assert.deepEqual(event.room, roomInviteBody.room);
});

test("validateEvent bounds a room invite's names and drops a malformed room", () => {
  const bounded = validateEvent({ ...roomInviteBody, room: { ...roomInviteBody.room, name: `  Zoo\ntrip ${'x'.repeat(200)}`, from: 'F'.repeat(100) } });
  assert.equal(bounded.room.name.length, 120);
  assert.ok(bounded.room.name.startsWith('Zoo trip'));
  assert.equal(bounded.room.from.length, 64);
  const { name: _name, from: _from, ...ids } = roomInviteBody.room;
  assert.deepEqual(validateEvent({ ...roomInviteBody, room: { ...ids, name: '  ', from: 7 } }).room, ids, 'a blank or odd name is left out');
  for (const room of [null, [], 'conduit-0123abcd', { ...ids, link: undefined }, { ...ids, link: 'has space' }, { ...ids, link: 'x'.repeat(49) },
    { ...ids, id: undefined }, { ...ids, id: '-leading-dash' }, { ...ids, id: 'bad/id' }, { ...ids, id: 'x'.repeat(129) }]) {
    assert.equal(validateEvent({ ...roomInviteBody, room }).room, undefined, JSON.stringify(room));
  }
  // Only a room invite carries a room's Link and names; a turn's reply,
  // failure, background task or approval carries the id of the room it
  // opens, and nothing else does.
  assert.deepEqual(validateEvent({ ...roomInviteBody, type: 'response.ready' }).room, { id: roomInviteBody.room.id });
  assert.equal(validateEvent({ ...roomInviteBody, type: 'input.needed' }).room, undefined);
});

// ── A reply in a group room its host hosts opens the room (hermes-conduit#2064)

const roomReplyBody = {
  type: 'response.ready',
  event_id: 'response:0123456789abcdef0123456789abcdef',
  session_id: 'bot-room-session',
  title: 'Zoo trip',
  body: 'Booked the tickets.',
  room: { id: 'room-zoo' },
};

test("validateEvent keeps the room id of a turn's push, and drops a malformed one", () => {
  for (const type of ['response.ready', 'turn.failed', 'background_task.finished', 'approval.needed']) {
    assert.deepEqual(validateEvent({ ...roomReplyBody, type }).room, { id: 'room-zoo' }, type);
    assert.deepEqual(validateEvent({ ...roomReplyBody, type, room: { id: 'room-zoo', name: 'Zoo trip' } }).room, { id: 'room-zoo' },
      'only the id rides');
    for (const room of [null, [], 'room-zoo', {}, { id: '-leading-dash' }, { id: 'bad/id' }, { id: 'x'.repeat(129) }]) {
      assert.equal(validateEvent({ ...roomReplyBody, type, room }).room, undefined, JSON.stringify(room));
    }
  }
});

test("a reply's room id rides in body.conduit with previews on and off, never in the top-level copy", () => {
  for (const show_previews of [true, false]) {
    const { payload } = notificationFor(validateEvent(roomReplyBody), { show_previews }, { id: 'gw-1' });
    assert.deepEqual(payload.body.conduit.room, { id: 'room-zoo' }, `previews ${show_previews}`);
    assert.equal(payload.body.conduit.session_id, 'bot-room-session', 'the chat still routes an app that knows no rooms');
    assert.equal(payload.conduit.room, undefined);
    assert.equal(payload.aps['mutable-content'], 1, 'the extension keeps one per room');
  }
  for (const type of ['turn.failed', 'background_task.finished']) {
    assert.equal(notificationFor(validateEvent({ ...roomReplyBody, type }), {}, { id: 'gw-1' }).payload.aps['mutable-content'], 1, type);
  }
  const approval = notificationFor(validateEvent({ ...roomReplyBody, type: 'approval.needed' }), {}, { id: 'gw-1' }).payload;
  assert.equal(approval.aps['mutable-content'], undefined, 'an approval keeps its own');
  const { payload } = notificationFor(validateEvent({ ...roomReplyBody, room: undefined }), { show_previews: true }, { id: 'gw-1' });
  assert.equal(payload.aps['mutable-content'], undefined, 'a push outside a room skips the extension, as before');
});

test("a room invite with previews off shows the generic copy and only the room's ids", () => {
  const { payload } = notificationFor(validateEvent(roomInviteBody), { show_previews: false }, { id: 'gw-1' });
  assert.deepEqual(payload.aps.alert, inviteCopy);
  assert.equal(payload.aps.sound, 'default', 'it waits on the user, so it chimes');
  assert.equal(payload.aps.category, undefined);
  assert.deepEqual(payload.body.conduit.room, { link: roomInviteBody.room.link, id: roomInviteBody.room.id });
  for (const shown of ['Zoo trip', 'Furina']) assert.ok(!JSON.stringify(payload).includes(shown), shown);
  assert.equal(payload.conduit.room, undefined, 'the top-level copy stays routing-only');
  const silenced = notificationFor(validateEvent(roomInviteBody), { attention_sound: false }, { id: 'gw-1' });
  assert.equal(silenced.payload.aps.sound, undefined);
});

test("a room invite with previews on shows the plugin copy and the room's names", () => {
  const { payload } = notificationFor(validateEvent(roomInviteBody), { show_previews: true }, { id: 'gw-1' });
  assert.deepEqual(payload.aps.alert, { title: 'Furina invited you to Zoo trip', body: 'Choose which of your agents join, or decline.' });
  assert.deepEqual(payload.body.conduit.room, roomInviteBody.room);
});

test('a room invite that would overflow APNs drops its room, never the notification', () => {
  const { payload } = notificationFor(validateEvent(roomInviteBody), { show_previews: true }, { id: 'g'.repeat(3000) });
  assert.equal(payload.body.conduit.room, undefined);
  assert.equal(payload.aps.alert.title, 'Furina invited you to Zoo trip');
});

test('room invites have their own preference, off until a Conduit that shows them turns it on', () => {
  assert.equal(normalizePreferences({}).room_invite, false);
  assert.equal(normalizePreferences({ room_invite: true }).room_invite, true);
});

test('a room invite goes only to a phone that turned them on, never to one registered before them', () => {
  // An app from before room invites would show one as a reply ("Response
  // ready"), so a phone that never said it takes them gets none.
  assert.equal(shouldDeliver({ enabled: true }, 'room.invite'), false, 'preferences stored before room invites');
  assert.equal(shouldDeliver(normalizePreferences({}), 'room.invite'), false);
  assert.equal(shouldDeliver(normalizePreferences({ room_invite: true }), 'room.invite'), true);
  assert.equal(shouldDeliver({ ...normalizePreferences({ room_invite: true }), enabled: false }, 'room.invite'), false);
  // Everything else still goes unless it's turned off, as before.
  for (const type of ['approval.needed', 'response.ready', 'phone.changes', 'location.requested', 'plugin.hello']) {
    assert.equal(shouldDeliver({ enabled: true }, type), true, type);
  }
  assert.equal(shouldDeliver({ enabled: true, turn_failed: false }, 'turn.failed'), false);
});

test('an encrypted room invite shows the generic copy and seals its room', () => {
  const event = validateEvent({ ...roomInviteBody, event_id: envelope.msg, e2e: { ...envelope, req: '' } });
  assert.equal(event.room, undefined);
  const { payload } = notificationFor(event, {}, { id: 'gw-1' });
  assert.deepEqual(payload.aps.alert, inviteCopy);
  assert.equal(payload.aps['mutable-content'], 1);
  assert.deepEqual(payload.conduit_e2e, event.e2e);
  for (const shown of ['Zoo trip', 'Furina', roomInviteBody.room.id]) assert.ok(!JSON.stringify(payload).includes(shown), shown);
});

// ── Inbox feed reports (feed.report) ─────────────────────────────────────

const feedReportBody = {
  type: 'feed.report',
  event_id: 'feed-report:0123456789abcdef0123456789abcdef',
  profile: 'default',
  title: 'Backups',
  body: 'Nightly backup failed on nas',
  level: 'active',
  feed: { id: 'f_0123456789ab', report: 'r_0123456789abcdef', name: 'Backups', severity: 'critical' },
};
const feedCopy = { title: 'New report', body: 'One of your Inbox feeds has a new report.' };

test('validateEvent accepts a feed report, keeps its feed and level, and drops a malformed feed', () => {
  const event = validateEvent(feedReportBody);
  assert.equal(event.type, 'feed.report');
  assert.deepEqual(event.feed, feedReportBody.feed);
  assert.equal(event.level, 'active');
  assert.equal(validateEvent({ ...feedReportBody, level: 'time-sensitive' }).level, 'time-sensitive');
  const ids = { id: feedReportBody.feed.id, report: feedReportBody.feed.report };
  assert.deepEqual(validateEvent({ ...feedReportBody, feed: { ...ids, name: '  ', severity: 'loud' } }).feed, ids);
  assert.equal(validateEvent({ ...feedReportBody, feed: { ...ids, name: 'x'.repeat(200) } }).feed.name.length, 60);
  for (const feed of [null, [], 'f_0123456789ab', { ...ids, id: 'f_XYZ' }, { ...ids, id: undefined }, { ...ids, report: 'r_1' },
    { ...ids, report: undefined }]) {
    assert.equal(validateEvent({ ...feedReportBody, feed }).feed, undefined, JSON.stringify(feed));
  }
  assert.equal(validateEvent({ ...feedReportBody, type: 'response.ready' }).feed, undefined, 'only a feed report carries one');
});

test("a feed report with previews off shows the generic copy and only the feed's ids", () => {
  const { payload, collapseId, threadId } = notificationFor(validateEvent(feedReportBody), { show_previews: false }, { id: 'gw-1' });
  assert.deepEqual(payload.aps.alert.title, feedCopy.title);
  assert.ok(payload.aps.alert.body.startsWith(feedCopy.body));
  assert.equal(payload.aps.sound, 'default');
  assert.equal(payload.aps['interruption-level'], 'active');
  assert.deepEqual(payload.body.conduit.feed, { id: 'f_0123456789ab', report: 'r_0123456789abcdef' });
  for (const shown of ['Backups', 'nas', 'critical']) assert.ok(!JSON.stringify(payload).includes(shown), shown);
  assert.equal(payload.conduit.feed, undefined, 'the top-level copy stays routing-only');
  // One thread per feed, one notification per report.
  const next = notificationFor(validateEvent({ ...feedReportBody, event_id: 'feed-report:fedcba9876543210fedcba9876543210',
    feed: { ...feedReportBody.feed, report: 'r_fedcba9876543210' } }), {}, { id: 'gw-1' });
  assert.equal(next.threadId, threadId);
  assert.notEqual(next.collapseId, collapseId);
  const other = notificationFor(validateEvent({ ...feedReportBody, feed: { ...feedReportBody.feed, id: 'f_ba9876543210' } }), {}, { id: 'gw-1' });
  assert.notEqual(other.threadId, threadId);
});

test("a feed report with previews on shows the feed's name and the report's title", () => {
  const { payload } = notificationFor(validateEvent(feedReportBody), { show_previews: true }, { id: 'gw-1' });
  assert.equal(payload.aps.alert.title, 'Backups');
  assert.equal(payload.aps.alert.body, 'Nightly backup failed on nas');
  assert.deepEqual(payload.body.conduit.feed, feedReportBody.feed);
});

test('feed reports have their own preference, off until a Conduit that shows them turns it on', () => {
  assert.equal(normalizePreferences({}).feed_report, false);
  assert.equal(shouldDeliver({ enabled: true }, 'feed.report'), false, 'preferences stored before feed reports');
  assert.equal(shouldDeliver(normalizePreferences({ feed_report: true }), 'feed.report'), true);
  assert.equal(shouldDeliver({ ...normalizePreferences({ feed_report: true }), enabled: false }, 'feed.report'), false);
});

test('an encrypted feed report shows the generic copy, keeps its level and is a notification of its own', () => {
  const event = validateEvent({ ...feedReportBody, event_id: envelope.msg, e2e: { ...envelope, req: '' } });
  assert.equal(event.feed, undefined);
  assert.equal(event.level, 'active', 'the level stays readable beside the envelope');
  const { payload, collapseId, threadId } = notificationFor(event, {}, { id: 'gw-1' });
  assert.deepEqual(payload.aps.alert, feedCopy);
  assert.equal(payload.aps['mutable-content'], 1);
  assert.equal(payload.aps['interruption-level'], 'active');
  for (const shown of ['Backups', 'nas', feedReportBody.feed.id]) assert.ok(!JSON.stringify(payload).includes(shown), shown);
  assert.ok(collapseId.startsWith('feed.report:') && collapseId.length <= 64);
  assert.ok(!collapseId.includes(threadId), 'not collapsed by its thread');
});

// ── Push levels (Pulse) ─────────────────────────────────────────────────

const replyBody = {
  type: 'response.ready',
  event_id: 'response:0123456789abcdef',
  session_id: 'pulse-1',
  profile: 'default',
  title: 'Pulse noticed something',
  body: 'Batteries at Costco',
};

test('a reply keeps a level the relay knows; any other is ignored, never refused', () => {
  for (const level of ['passive', 'active', 'time-sensitive']) {
    assert.equal(validateEvent({ ...replyBody, level }).level, level);
  }
  for (const level of [undefined, null, '', 'critical', 'loud', 1, ['passive'], { level: 'passive' }]) {
    assert.equal(validateEvent({ ...replyBody, level }).level, undefined, JSON.stringify(level));
  }
  assert.equal(validateEvent({ ...callBody, level: 'passive' }).level, undefined, 'a level belongs to replies only');
  assert.equal(validateEvent({ ...phoneBody, level: 'time-sensitive' }).level, undefined);
  const sealed = validateEvent({ ...replyBody, level: 'time-sensitive', event_id: envelope.msg, e2e: { ...envelope, req: '' } });
  assert.equal(sealed.level, 'time-sensitive', 'the level stays readable beside the envelope');
  assert.equal(sealed.title, undefined);
});

test("a level sets the alert's interruption level and Lock Screen relevance, plaintext or sealed", () => {
  const scores = { passive: 0.2, active: 0.5, 'time-sensitive': 0.9 };
  for (const [level, score] of Object.entries(scores)) {
    const plain = notificationFor(validateEvent({ ...replyBody, level }), preferences, { id: 'gw-1' }).payload;
    assert.equal(plain.aps['interruption-level'], level);
    assert.equal(plain.aps['relevance-score'], score);
    assert.deepEqual(plain.aps.alert, { title: 'Pulse noticed something', body: 'Batteries at Costco' });
    const sealed = notificationFor(validateEvent({ ...replyBody, level, event_id: envelope.msg, e2e: { ...envelope, req: '' } }), preferences, { id: 'gw-1' }).payload;
    assert.equal(sealed.aps['interruption-level'], level);
    assert.equal(sealed.aps['relevance-score'], score);
    assert.equal(sealed.aps['mutable-content'], 1);
    assert.deepEqual(sealed.conduit, { type: 'response.ready', e2e: 1, gateway_id: 'gw-1' }, 'the level rides only in aps');
  }
  const unset = notificationFor(validateEvent(replyBody), preferences, { id: 'gw-1' }).payload;
  assert.equal('interruption-level' in unset.aps, false, 'with no level the push goes as before');
  assert.equal('relevance-score' in unset.aps, false);
  // An envelope too big to carry is dropped; the generic alert keeps its level.
  const event = validateEvent({ ...replyBody, level: 'passive', event_id: envelope.msg, e2e: { ...envelope, req: '', ct: 'A'.repeat(2600) } });
  const dropped = notificationFor(event, {}, { id: 'g'.repeat(1400) }).payload;
  assert.equal(dropped.conduit_e2e, undefined);
  assert.equal(dropped.aps['interruption-level'], 'passive');
});

test('safePath parameterizes resource identifiers in access logs', () => {
  const cases = [
    ['/v1/rings/ring123/settled', '/v1/rings/:id/settled'],
    ['/v1/rings/ring123/session?wait=20', '/v1/rings/:id/session'],
    ['/v1/installations', '/v1/installations'],
    ['/v1/installations/11111111-2222-3333-4444-555555555555', '/v1/installations/:id'],
    ['/v1/installations/11111111-2222-3333-4444-555555555555/pairings', '/v1/installations/:id/pairings'],
    ['/v1/installations/11111111-2222-3333-4444-555555555555/live-activities', '/v1/installations/:id/live-activities'],
    ['/v1/installations/11111111-2222-3333-4444-555555555555/live-activities/start-token', '/v1/installations/:id/live-activities/start-token'],
    ['/v1/installations/11111111-2222-3333-4444-555555555555/gateways/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee', '/v1/installations/:id/gateways/:id'],
    ['/v1/decisions/conduit-push-secret123', '/v1/decisions/:id'],
    ['/v1/decisions/conduit-push-secret123/respond', '/v1/decisions/:id/respond'],
    ['/v1/watch-tools/grants', '/v1/watch-tools/grants'],
    ['/v1/watch-tools/grants/grant_abc', '/v1/watch-tools/grants/:id'],
    ['/v1/watch-tools/grants/grant_abc/calls', '/v1/watch-tools/grants/:id/calls'],
    ['/v1/watch-tools/grants/grant_abc/calls/call_xyz', '/v1/watch-tools/grants/:id/calls/:id'],
    ['/v1/watch-tools/grants/grant_abc/results/call_xyz', '/v1/watch-tools/grants/:id/results/:id'],
    ['/v1/watch-audio/grant_abc/watch', '/v1/watch-audio/:id/watch'],
    ['/v1/watch-audio/grant_abc/host', '/v1/watch-audio/:id/host'],
    ['/v1/crash-reports', '/v1/crash-reports'],
    ['/v1/crash-reports/report-2026-abc', '/v1/crash-reports/:id'],
    ['/healthz', '/healthz'],
    ['/v1/events', '/v1/events'],
  ];
  for (const [input, expected] of cases) {
    assert.equal(safePath(input), expected, input);
  }
  assert.equal(safePath('http://[::1'), '/invalid');
});

test('clientNetwork groups IPv4 by /24 and IPv6 by /48', () => {
  assert.equal(clientNetwork('203.0.113.1'), '203.0.113.0/24');
  assert.equal(clientNetwork('203.0.113.254'), '203.0.113.0/24');
  assert.equal(clientNetwork('::ffff:203.0.113.9'), '203.0.113.0/24');
  assert.equal(clientNetwork('2001:db8:abcd:0001::1'), '2001:db8:abcd::/48');
  assert.equal(clientNetwork('2001:db8:abcd:ffff::99%en0'), '2001:db8:abcd::/48');
  assert.equal(clientNetwork('unknown'), 'unknown');
});

test('a computer\'s settle stops the other devices as the Watch, with no start, and no later than the ring\'s minute', () => {
  const ring = { id: 'a'.repeat(22), createdAt: 1_800_000_000_000, settled: { by: 'computer', outcome: 'answered' }, start: 'c'.repeat(200) };
  const fresh = settlePushFor(ring, { topic: 'com.milim.relay', nowSeconds: 1_800_000_010 });
  assert.deepEqual(fresh.payload, { aps: {}, conduit: { ring: { id: 'a'.repeat(22), settled: 'answered', by: 'watch' } } });
  assert.equal(fresh.expiration, 1_800_000_060, 'a minute from the settle at most, and from the ring');
  const late = settlePushFor(ring, { topic: 'com.milim.relay', nowSeconds: 1_800_000_030 });
  assert.equal(late.expiration, 1_800_000_060, 'not 60 s from a settle 30 s into the ring');
  const phone = settlePushFor({ ...ring, settled: { by: 'phone', outcome: 'declined' } }, { topic: 'com.milim.relay', nowSeconds: 1_800_000_030 });
  assert.equal(phone.expiration, 1_800_000_090, 'a phone settle keeps its own minute');
  const declined = settlePushFor({ ...ring, settled: { by: 'computer', outcome: 'declined' } }, { topic: 'com.milim.relay', nowSeconds: 1_800_000_010 });
  assert.deepEqual(declined.payload, { aps: {}, conduit: { ring: { id: 'a'.repeat(22), settled: 'declined', by: 'watch' } } },
    'a computer decline stops the other device as declined, never answered');
});
