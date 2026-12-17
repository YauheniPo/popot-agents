import assert from 'node:assert/strict';
import test from 'node:test';
import { driveBridge } from './helpers/pi_bridge_driver.mjs';

test('relays approved tool rounds until the worker stops', async () => {
  const result = await driveBridge([
    { model: 'test', tools: [{ name: 'read_file' }], history: [], guidance: [] },
    { message: { tool_calls: ['a', 'b'].map(id => ({
      id, function: { name: 'read_file', arguments: '{}' },
    })) }, parallel: true },
    { output: 'first' },
    { output: 'second' },
    { done: true },
  ]);
  assert.equal(result.error, null);
  assert.equal(result.destroyed, true);
  assert.deepEqual(result.actions, [
    { action: 'prepare' },
    { action: 'model', messages: [] },
    { action: 'tool', name: 'read_file', id: 'a', rejected: false },
    { action: 'tool', name: 'read_file', id: 'b', rejected: false },
    { action: 'finish' },
  ]);
});
