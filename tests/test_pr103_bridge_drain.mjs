import assert from 'node:assert/strict';
import { Readable } from 'node:stream';
import test from 'node:test';

test('waits for stdout drain when a bridge write is backpressured', async () => {
  const writes = [];
  const originalWrite = process.stdout.write;
  let first = true;
  process.stdout.write = (data, ...args) => {
    if (typeof data !== 'string') return originalWrite.call(process.stdout, data, ...args);
    writes.push(JSON.parse(data));
    if (first) {
      first = false;
      setImmediate(() => process.stdout.emit('drain'));
      return false;
    }
    return true;
  };
  const stdin = Readable.from([
    JSON.stringify({ model: 'test', tools: [], history: [], guidance: [] }) + '\n',
    JSON.stringify({ done: true }) + '\n',
  ]);
  let destroyed = false;
  const originalDestroy = stdin.destroy.bind(stdin);
  stdin.destroy = (...args) => {
    destroyed = true;
    return originalDestroy(...args);
  };
  const stdinDescriptor = Object.getOwnPropertyDescriptor(process, 'stdin');
  Object.defineProperty(process, 'stdin', { value: stdin, configurable: true });
  let error = null;
  try {
    await import(new URL('../popot_agents/worker/pi/bridge.mjs', import.meta.url).href);
  } catch (caught) {
    error = caught;
  } finally {
    process.stdout.write = originalWrite;
    if (stdinDescriptor) Object.defineProperty(process, 'stdin', stdinDescriptor);
    else delete process.stdin;
  }
  assert.equal(error, null);
  assert.equal(destroyed, true);
  assert.equal(writes.length, 2);
  assert.equal(writes[1].action, 'model');
});
