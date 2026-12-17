import assert from 'node:assert/strict';
import test from 'node:test';
import { driveBridge } from './helpers/pi_bridge_driver.mjs';

test('fails clearly when the worker closes stdin before replying', async () => {
  const result = await driveBridge([]);
  assert.match(result.error.message, /Worker closed the Pi bridge/);
  assert.equal(result.destroyed, true);
  assert.deepEqual(
    result.actions.map(({ fd, action }) => [fd, action]),
    [[1, 'round']],
  );
});
