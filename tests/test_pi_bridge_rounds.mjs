import assert from 'node:assert/strict';
import test from 'node:test';
import { driveBridge } from './helpers/pi_bridge_driver.mjs';

test('continues and stops across model rounds without tool calls', async () => {
  const result = await driveBridge([
    { model: 'test', tools: [], history: [], guidance: [] },
    { message: { content: 'first' } },
    { settled: true },
    { model: 'test', tools: [], append: [], guidance: [] },
    { message: { content: 'second' } },
    { done: true },
  ]);
  assert.equal(result.error, null);
  assert.equal(result.destroyed, true);
  assert.deepEqual(result.actions.map(entry => entry.action),
    ['prepare', 'model', 'finish', 'prepare', 'model', 'finish']);
  assert.deepEqual(result.actions[4].messages, [{ role: 'assistant', content: 'first' }]);
});
