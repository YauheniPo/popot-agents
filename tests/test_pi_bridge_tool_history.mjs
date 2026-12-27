import assert from 'node:assert/strict';
import test from 'node:test';
import { driveBridge } from './helpers/pi_bridge_driver.mjs';

test('preserves tool IDs and failure details when a response reaches its length limit', async () => {
  const history = [
    { role: 'assistant', content: '', tool_calls: [
      { id: 'known-call', function: { name: 'read_file', arguments: '{}' } }] },
    { role: 'tool', tool_call_id: 'known-call', content: 'plain' },
    { role: 'tool', tool_call_id: 'unknown-call', content: 'plain' },
    { role: 'tool', tool_call_id: 'shell-ok', name: 'shell', content: 'exit_code=0\nok' },
    { role: 'tool', tool_call_id: 'shell-fail', name: 'shell', content: 'exit_code=2\nbad' },
    { role: 'tool', tool_call_id: 'json-fail', name: 'read_file', content: '{"isError":true}' },
    { role: 'tool', tool_call_id: 'json-code', name: 'read_file', content: '{"exit_code":2}' },
    { role: 'tool', tool_call_id: 'json-ok', name: 'read_file', content: '{"exit_code":0}' },
  ];
  const result = await driveBridge([
    { model: 'test', tools: [], history, guidance: [] },
    { message: { content: 'length-limited' }, finishReason: 'length',
      usage: { prompt_tokens: 5, completion_tokens: 3, total_tokens: 8 }, parallel: false },
    { done: true },
  ]);
  assert.equal(result.error, null);
  assert.equal(result.destroyed, true);
  assert.equal(result.actions[0].action, 'prepare');
  assert.equal(result.actions[1].action, 'model');
  assert.deepEqual(result.actions[1].messages, history);
  assert.equal(result.actions[2].action, 'finish');
});
