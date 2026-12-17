import fs from 'node:fs';
import { syncBuiltinESMExports } from 'node:module';
import { Readable } from 'node:stream';

const BRIDGE_URL = new URL('../../popot_agents/worker/pi/bridge.mjs', import.meta.url).href;

export async function driveBridge(replies) {
  const writes = [];
  const originalWriteSync = fs.writeSync;
  fs.writeSync = (fd, data) => {
    writes.push({ fd, data: String(data) });
    return String(data).length;
  };
  syncBuiltinESMExports();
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
    fs.writeSync = originalWriteSync;
    syncBuiltinESMExports();
    if (stdinDescriptor) Object.defineProperty(process, 'stdin', stdinDescriptor);
    else delete process.stdin;
  }
  return {
    actions: writes.map(({ fd, data }) => ({ fd, action: JSON.parse(data) })),
    destroyed,
    error,
  };
}
