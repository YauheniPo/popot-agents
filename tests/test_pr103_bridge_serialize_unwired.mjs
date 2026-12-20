import assert from 'node:assert/strict';
import test from 'node:test';
import { driveBridge } from './helpers/pi_bridge_driver.mjs';

test('serializes executed tool results into the next provider request', async () => {
  const result = await driveBridge([
    { model: 'test', tools: [{ name: 'read_file' }], history: [], guidance: [] },
    { message: { tool_calls: [{ id: 'a', function: { name: 'read_file', arguments: '{}' } }] } },
    { output: 'first' },
    { done: false },
    { model: 'test', tools: [{ name: 'read_file' }], append: [], guidance: [] },
    { done: true },
  ]);
  assert.equal(result.error, null);
  assert.equal(result.destroyed, true);
  assert.equal(result.actions.length, 6);
  assert.equal(result.actions[5].action, 'model');
  const serialized = result.actions[5].messages.find(message => message.role === 'tool');
  assert.equal(serialized.tool_call_id, 'a');
  assert.equal(serialized.content, 'first');
});
