import assert from 'node:assert/strict';
import test from 'node:test';
import { driveBridge } from './helpers/pi_bridge_driver.mjs';

test('relays approved tool rounds until the worker stops', async () => {
  const result = await driveBridge([
    {},
    { toolCount: 2 },
    { output: 'first' },
    { output: 'second', done: true },
  ]);
  assert.equal(result.error, null);
  assert.equal(result.destroyed, true);
  assert.deepEqual(
    result.actions.map(({ fd, action }) => [fd, action]),
    [[1, 'round'], [1, 'model'], [1, 'tool'], [1, 'tool']],
  );
});
