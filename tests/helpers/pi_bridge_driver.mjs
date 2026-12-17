import { Readable } from 'node:stream';

const BRIDGE_URL = new URL('../../popot_agents/worker/pi/bridge.mjs', import.meta.url).href;

export async function driveBridge(replies) {
  const writes = [];
  const originalWrite = process.stdout.write;
  process.stdout.write = (data, ...args) => {
    // The test runner writes binary frames to the same stream.
    if (typeof data !== 'string') return originalWrite.call(process.stdout, data, ...args);
    writes.push(JSON.parse(data));
    return true;
  };
  const stdin = Readable.from(replies.map((reply) => JSON.stringify(reply) + '\n'));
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
    await import(BRIDGE_URL);
  } catch (caught) {
    error = caught;
  } finally {
    process.stdout.write = originalWrite;
    if (stdinDescriptor) Object.defineProperty(process, 'stdin', stdinDescriptor);
    else delete process.stdin;
  }
  return {
    actions: writes,
    destroyed,
    error,
  };
}
