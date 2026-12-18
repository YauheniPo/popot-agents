import assert from 'node:assert/strict';
import test from 'node:test';
import { driveBridge } from './helpers/pi_bridge_driver.mjs';

test('reports invalid JSON tool calls as rejected before execution', async () => {
  const result = await driveBridge([
    { model: 'test', tools: [{ name: 'read_file' }], history: [], guidance: [] },
    { message: { tool_calls: [{ id: 'bad', function: { name: 'read_file', arguments: '{' } }] } },
    { output: 'rejected-output' },
    { done: true },
  ]);
  assert.equal(result.error, null);
  assert.equal(result.destroyed, true);
  assert.equal(result.actions[2].action, 'tool');
  assert.equal(result.actions[2].rejected, true);
  assert.equal(result.actions[3].action, 'finish');
});
