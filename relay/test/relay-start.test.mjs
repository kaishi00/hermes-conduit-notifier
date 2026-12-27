import { strict as assert } from 'node:assert';
import { generateKeyPairSync } from 'node:crypto';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';

import { startRelay } from '../test-support/relay.mjs';

test('a test whose port another relay has stops there, instead of talking to that one', async () => {
  const other = createServer((_request, response) => response.end('{"ok":true}')); // answers /healthz, as a relay does
  await new Promise((resolve) => other.listen(0, '127.0.0.1', resolve));
  const dir = mkdtempSync(join(tmpdir(), 'conduit-relay-start-'));
  const keyPath = join(dir, 'ephemeral-key.pem');
  writeFileSync(keyPath, generateKeyPairSync('ec', { namedCurve: 'P-256' }).privateKey.export({ type: 'sec1', format: 'pem' }));
  const env = {
    DATA_PATH: join(dir, 'relay.json'), APNS_KEY_PATH: keyPath, APNS_KEY_ID: 'AAAAAAAAAA', APNS_TEAM_ID: 'BBBBBBBBBB',
    APNS_TOPIC: 'com.milim.relay', APNS_MODE: 'accept', RELAY_TEST_SEAMS: '1',
  };
  try {
    await assert.rejects(startRelay(other.address().port, env), /ended before it listened[\s\S]*EADDRINUSE/);
  } finally {
    await new Promise((resolve) => other.close(resolve));
    rmSync(dir, { recursive: true, force: true });
  }
});
