import assert from 'node:assert/strict';
import test from 'node:test';
import { driveBridge } from './helpers/pi_bridge_driver.mjs';

test('waits for stdout drain before the next bridge request', async () => {
  const result = await driveBridge([
    { model: 'test', tools: [], history: [], guidance: [] },
    { done: true },
  ], { backpressure: true });
  assert.equal(result.error, null);
  assert.equal(result.destroyed, true);
  assert.equal(result.writesAtDrain, 1);
  assert.deepEqual(result.actions, [
    { action: 'prepare' },
    { action: 'model', messages: [] },
  ]);
});
