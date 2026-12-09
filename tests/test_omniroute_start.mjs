import assert from 'node:assert/strict';
import fs, {mkdtempSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import Module, {registerHooks, syncBuiltinESMExports} from 'node:module';
import {pathToFileURL} from 'node:url';
import {execFileSync} from 'node:child_process';
import {test} from 'node:test';

const comboSource = 'async function _(a){let b=a.combo?.traceInvocationId;const d=new Response();' +
  'd.headers.set("X-OmniRoute-Combo-Trace",b);return b}\nexport const combo = _;\n';

function fixture(t) {
  const root = mkdtempSync(join(tmpdir(), 'popot-combo-'));
  t.after(() => fs.rmSync(root, {recursive: true, force: true}));
  return root;
}

test('deployment launcher enables the pinned cooldown preload before starting the gateway', async t => {
  const root = fixture(t);
  const key = join(root, 'key.pem');
  const cert = join(root, 'cert.pem');
  execFileSync('openssl', ['req', '-x509', '-nodes', '-newkey', 'rsa:2048', '-days', '1',
    '-subj', '/CN=localhost', '-keyout', key, '-out', cert], {stdio: 'ignore'});
  const env = {...process.env};
  const originalRead = fs.readFileSync;
  const originalList = fs.readdirSync;
  const chunks = '/app/.build/next/server/chunks';
  const route = join(root, 'combo.js');
  writeFileSync(route, comboSource);
  const mocks = [
    t.mock.method(fs, 'readFileSync', (file, ...args) => {
      if (file === '/app/package.json') return JSON.stringify({version: '3.8.51'});
      if (file === '/app/popot-omniroute-settings.json') return JSON.stringify({
        logging: {pipelineMaxSizeKB: 10, textLimitChars: 1000}, routing: {failedTargetCooldownSeconds: 2},
      });
      if (file === chunks + '/combo.js') return comboSource;
      return originalRead(file, ...args);
    }),
    t.mock.method(fs, 'readdirSync', (path, ...args) => path === chunks ? ['combo.js'] : originalList(path, ...args)),
  ];
  const originalRealpath = fs.realpathSync;
  mocks.push(t.mock.method(fs, 'realpathSync', (path, ...args) =>
    originalRealpath(path === chunks + '/combo.js' ? route : path, ...args)));
  syncBuiltinESMExports();
  const redirects = registerHooks({resolve(specifier, context, next) {
    if (specifier === './popot-conversation-fallback.mjs') {
      return next(new URL('../ax_local/omniroute_conversation_fallback.mjs', import.meta.url).href, context);
    }
    if (specifier === './dev/run-standalone.mjs') return next('data:text/javascript,export default true', context);
    return next(specifier, context);
  }});
  t.after(() => {
    redirects.deregister();
    for (const mock of mocks) mock.mock.restore();
    syncBuiltinESMExports();
    for (const name of Object.keys(process.env)) if (!(name in env)) delete process.env[name];
    Object.assign(process.env, env);
    delete globalThis.__popotRunCooldown;
  });
  process.env.OMNIROUTE_TLS_KEY = key;
  process.env.OMNIROUTE_TLS_CERT = cert;
  await import('../ax_local/omniroute_start.mjs');
  assert.equal(process.env.POPOT_OMNIROUTE_RUN_COOLDOWN, '1');
  assert.match(process.env.NODE_OPTIONS, /--import=\/app\/popot-run-cooldown\.mjs/);
  let cooldownHook;
  const register = registerHooks;
  mocks.push(t.mock.method(Module, 'registerHooks', options => {
    cooldownHook = options;
    return register(options);
  }));
  syncBuiltinESMExports();
  const {installPinnedRunCooldown} = await import('../ax_local/omniroute_run_cooldown.mjs');
  writeFileSync(join(root, 'package.json'), JSON.stringify({version: 'unknown'}));
  assert.throws(() => installPinnedRunCooldown(root), /Unsupported OmniRoute/);
  assert.equal(typeof globalThis.__popotRunCooldown, 'function');
  const url = pathToFileURL(originalRealpath(route)).href;
  const result = cooldownHook.load(url, {}, () => ({format: 'commonjs', source: null}));
  assert.match(result.source, /a=globalThis\.__popotRunCooldown\(a\)/);
});
