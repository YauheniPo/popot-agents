import assert from 'node:assert/strict';
import test from 'node:test';
import { driveBridge } from './helpers/pi_bridge_driver.mjs';

test('terminates without asking for another tool after the worker stops', async () => {
  const result = await driveBridge([
    { model: 'test', tools: [{ name: 'read_file' }], history: [], guidance: [] },
    { done: true },
  ]);
  assert.equal(result.error, null);
  assert.equal(result.destroyed, true);
  assert.deepEqual(result.actions, [{ action: 'prepare' }, { action: 'model', messages: [] }]);
});
