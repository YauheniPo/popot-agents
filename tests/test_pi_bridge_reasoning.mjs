import assert from 'node:assert/strict';
import test from 'node:test';
import { driveBridge } from './helpers/pi_bridge_driver.mjs';

test('restores provider history and strips assistant reasoning before the last user', async () => {
  const history = [
    { role: 'assistant', content: 'earlier', reasoning: 'hidden', reasoning_content: 'also hidden',
      tool_calls: [{ id: 'old-call', function: { name: 'read_file', arguments: '{}' } }] },
    { role: 'tool', tool_call_id: 'old-call', name: 'read_file', content: '{"isError":true}' },
    { role: 'user', content: 'current' },
  ];
  const result = await driveBridge([
    { model: 'test', tools: [], history, guidance: [], stripReasoning: true },
    { done: true },
  ]);
  assert.equal(result.error, null);
  assert.equal(result.destroyed, true);
  assert.equal(result.actions.length, 2);
  assert.equal(result.actions[0].action, 'prepare');
  assert.equal(result.actions[1].action, 'model');
  const [assistant, tool, user] = result.actions[1].messages;
  assert.equal(assistant.role, 'assistant');
  assert.equal('reasoning' in assistant, false);
  assert.equal('reasoning_content' in assistant, false);
  assert.equal(tool.role, 'tool');
  assert.equal(tool.tool_call_id, 'old-call');
  assert.equal(user.role, 'user');
});
