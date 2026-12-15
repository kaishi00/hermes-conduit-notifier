import { strict as assert } from 'node:assert';
import { test } from 'node:test';

import { DEFAULT_BUDGETS, DEFAULT_CALL_LIMITS, DEFAULT_LIVE_ACTIVITY_LIMITS, DEFAULT_STORE_LIMITS, DEFAULT_WATCH_LIMITS, limitsFromEnv } from '../src/limits.mjs';

test('relay limits default when unset or empty and accept positive integer overrides', () => {
  assert.deepEqual(limitsFromEnv({}), {
    storeLimits: { ...DEFAULT_STORE_LIMITS },
    watchLimits: { ...DEFAULT_WATCH_LIMITS },
    budgets: { ...DEFAULT_BUDGETS },
    callLimits: { ...DEFAULT_CALL_LIMITS },
    liveActivityLimits: { ...DEFAULT_LIVE_ACTIVITY_LIMITS },
  });
  assert.deepEqual(limitsFromEnv({ RELAY_MAX_INSTALLATIONS: '', RELAY_EVENTS_PER_MINUTE: '  ' }).storeLimits, { ...DEFAULT_STORE_LIMITS },
    'Compose passes unset optional variables as empty strings');

  const configured = limitsFromEnv({
    RELAY_MAX_INSTALLATIONS: '200000',
    RELAY_MAX_GATEWAYS_PER_INSTALLATION: '128',
    RELAY_MAX_EVENT_IDS_PER_INSTALLATION: '10000',
    RELAY_MAX_EVENT_IDS: '1000000',
    RELAY_MAX_ACTIVE_DECISIONS: '4096',
    RELAY_MAX_RETAINED_DECISIONS: ' 16384 ',
    RELAY_REGISTRATIONS_PER_MINUTE: '60',
    RELAY_TOKEN_CHALLENGES_PER_MINUTE: '480',
    RELAY_EVENTS_PER_MINUTE: '12000',
    RELAY_DEVICE_CHANGES_PER_MINUTE: '480',
    RELAY_DECISION_ACTIONS_PER_MINUTE: '1200',
    RELAY_REVOCATIONS_PER_MINUTE: '48',
    RELAY_MAX_WATCH_GRANTS: '4096',
    RELAY_MAX_WATCH_GRANTS_PER_GATEWAY: '8',
    RELAY_WATCH_CALLS_PER_MINUTE: '2400',
    RELAY_MAX_WATCH_AUDIO_BRIDGES: '50',
    RELAY_MAX_WATCH_AUDIO_BRIDGES_PER_GATEWAY: '1',
    RELAY_CALLS_PER_INSTALLATION_PER_DAY: '30',
    RELAY_MAX_LIVE_ACTIVITIES: '100000',
    RELAY_MAX_LIVE_ACTIVITIES_PER_INSTALLATION: '4',
    RELAY_LIVE_ACTIVITY_REGISTRATIONS_PER_MINUTE: '6000',
    RELAY_LIVE_ACTIVITY_UPDATES_PER_MINUTE: '60000',
  });
  assert.deepEqual(configured.liveActivityLimits, { maxActivities: 100_000, maxPerInstallation: 4 });
  assert.deepEqual(configured.callLimits, { callsPerInstallationPerDay: 30 });
  assert.deepEqual(configured.storeLimits, {
    ...DEFAULT_STORE_LIMITS,
    maxInstallations: 200_000,
    maxGatewaysPerInstallation: 128,
    maxEventIdsPerInstallation: 10_000,
    maxGlobalEventIds: 1_000_000,
    activeGlobal: 4_096,
    retainedGlobal: 16_384,
  });
  assert.deepEqual(configured.budgets, {
    registrationsPerMinute: 60,
    tokenChallengesPerMinute: 480,
    eventsPerMinute: 12_000,
    deviceChangesPerMinute: 480,
    decisionActionsPerMinute: 1_200,
    revocationsPerMinute: 48,
    watchCallsPerMinute: 2_400,
    liveActivityRegistrationsPerMinute: 6_000,
    liveActivityUpdatesPerMinute: 60_000,
  });
  assert.deepEqual(configured.watchLimits, {
    maxGrants: 4_096,
    maxGrantsPerGateway: 8,
    maxAudioBridges: 50,
    maxAudioBridgesPerGateway: 1,
  });
});

test('an invalid relay limit names its variable instead of disabling the bound', () => {
  for (const value of ['0', '-1', '1.5', '10k', 'Infinity', '9007199254740993']) {
    assert.throws(() => limitsFromEnv({ RELAY_MAX_EVENT_IDS: value }), /^Error: RELAY_MAX_EVENT_IDS must be a positive integer\.$/, value);
  }
});

test('one iPhone may be asked to ring 240 times a day: room for four profiles at their own 60 (issue 1507)', () => {
  assert.equal(DEFAULT_CALL_LIMITS.callsPerInstallationPerDay, 240);
  assert.equal(limitsFromEnv({}).callLimits.callsPerInstallationPerDay, 240);
});
