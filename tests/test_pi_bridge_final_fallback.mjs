import assert from 'node:assert/strict';
import test from 'node:test';
import { driveBridge } from './helpers/pi_bridge_driver.mjs';

test('falls back to a final evidence-only request without tool replay', async () => {
  const result = await driveBridge([
    { model: 'test', tools: [], history: [], guidance: [] },
    { final: true, guidance: [{ role: 'user', content: 'guidance' }] },
    { message: { content: 'final answer' }, parallel: false },
    { done: true },
  ]);
  assert.equal(result.error, null);
  assert.equal(result.destroyed, true);
  assert.equal(result.actions.length, 4);
  assert.equal(result.actions[1].action, 'model');
  assert.equal(result.actions[2].action, 'model');
  assert.equal(result.actions[2].messages.length, 1);
  assert.equal(result.actions[2].messages[0].content, 'guidance');
});
