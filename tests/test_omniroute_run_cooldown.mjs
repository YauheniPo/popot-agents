import fs, {mkdtempSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';
import assert from 'node:assert/strict';
import {test} from 'node:test';
import {RunCooldown, installRunCooldown, patchComboRunCooldown} from '../ax_local/omniroute_run_cooldown.mjs';

const headers = run => new Headers({'X-Popot-Root-Session-Id': 'a'.repeat(16),
  'X-Popot-Run-Id': run.repeat(32)});

function fixture() {
  let now = 0;
  const policy = new RunCooldown(300, () => now);
  const calls = [];
  const options = {requestHeaders: headers('b'), signal: new AbortController().signal,
    handleSingleModel: async (_body, model) => {
      calls.push(model);
      return new Response('{}', {status: model === 'provider/first' ? 503 : 200});
    }};
  async function dispatch(input = options) {
    const scoped = policy.wrap(input);
    for (const model of ['provider/first', 'provider/second']) {
      if (await scoped.isModelAvailable(model) !== true) continue;
      const response = await scoped.handleSingleModel({}, model);
      if (response.ok) return model;
    }
    return null;
  }
  return {policy, options, calls, dispatch, advance: value => {now = value;}};
}

test('failed target is skipped for five minutes, then retried in original priority order', async () => {
  const f = fixture();
  assert.equal(await f.dispatch(), 'provider/second');
  f.advance(299999);
  assert.equal(await f.dispatch(), 'provider/second');
  assert.deepEqual(f.calls, ['provider/first', 'provider/second', 'provider/second']);
  f.advance(300000);
  await f.dispatch();
  assert.deepEqual(f.calls.slice(-2), ['provider/first', 'provider/second']);
});

test('children share run exclusions; a different run remains independent', async () => {
  const f = fixture();
  await f.dispatch();
  await f.dispatch({...f.options, requestHeaders: new Headers({...Object.fromEntries(headers('b')),
    'x-popot-session-id': 'd'.repeat(16)})});
  assert.equal(f.calls.filter(x => x === 'provider/first').length, 1);
  await f.dispatch({...f.options, requestHeaders: headers('c')});
  assert.equal(f.calls.filter(x => x === 'provider/first').length, 2);
});

test('missing or invalid correlation does not change ordinary gateway requests', () => {
  const {policy, options} = fixture();
  for (const requestHeaders of [null, new Headers(), headers('x')]) {
    const input = {...options, requestHeaders};
    assert.equal(policy.wrap(input), input);
  }
});

test('native availability results and target arguments are preserved', async () => {
  const {policy, options} = fixture();
  const target = {connectionId: 'one'};
  const scoped = policy.wrap({...options, isModelAvailable: (model, actual) => {
    assert.equal(actual, target);
    return model === 'missing' ? 'model_not_in_catalog' : false;
  }});
  assert.equal(await scoped.isModelAvailable('missing', target), 'model_not_in_catalog');
  assert.equal(await scoped.isModelAvailable('other', target), false);
});

test('dispatch guard covers paths that bypass the native availability pre-check', async () => {
  const f = fixture();
  const scoped = f.policy.wrap(f.options);
  await scoped.handleSingleModel({}, 'provider/first');
  const blocked = await scoped.handleSingleModel({}, 'provider/first');
  assert.equal(blocked.status, 429);
  assert.equal(blocked.headers.get('Retry-After'), '300');
  assert.deepEqual(f.calls, ['provider/first']);
  f.advance(300000);
  await scoped.handleSingleModel({}, 'provider/first');
  assert.deepEqual(f.calls, ['provider/first', 'provider/first']);
});

test('network failure blocks target; canceled root does not', async () => {
  const f = fixture();
  const failure = new Error('transport failed');
  const broken = {...f.options, handleSingleModel: async () => {throw failure;}};
  await assert.rejects(f.policy.wrap(broken).handleSingleModel({}, 'broken'), error => error === failure);
  assert.equal(await f.policy.wrap(f.options).isModelAvailable('broken'), false);
  const cancel = new AbortController();
  cancel.abort();
  await assert.rejects(f.policy.wrap({...broken, signal: cancel.signal})
    .handleSingleModel({}, 'canceled'), error => error === failure);
  assert.equal(await f.policy.wrap(f.options).isModelAvailable('canceled'), true);
});

test('all excluded targets return without dispatch or waiting', async () => {
  const f = fixture();
  const scoped = f.policy.wrap({...f.options, handleSingleModel: async () => new Response('{}', {status: 500})});
  for (const model of ['provider/first', 'provider/second']) await scoped.handleSingleModel({}, model);
  assert.equal(await f.dispatch(), null);
  assert.deepEqual(f.calls, []);
});

test('an already dispatched sibling can finish; calls after the error are blocked', async () => {
  const f = fixture();
  const pending = [];
  const scoped = f.policy.wrap({...f.options, handleSingleModel: () =>
    new Promise(resolve => pending.push(resolve))});
  const first = scoped.handleSingleModel({}, 'shared');
  const sibling = scoped.handleSingleModel({}, 'shared');
  assert.equal(pending.length, 2);
  pending[0](new Response('{}', {status: 503}));
  await first;
  assert.equal((await scoped.handleSingleModel({}, 'shared')).status, 429);
  assert.equal(pending.length, 2);
  pending[1](new Response('{}', {status: 200}));
  assert.equal((await sibling).status, 200);
  assert.equal(await scoped.isModelAvailable('shared'), false);
});

test('configuration rejects an invalid delay', () => {
  for (const value of [undefined, 0, -1, '300', NaN, Infinity]) {
    assert.throws(() => new RunCooldown(value), /positive integer/);
  }
});

test('pinned bundle patch wraps the real combo entry exactly once and rejects drift', () => {
  const source = 'async function _(a){let b=a.combo?.traceInvocationId,c=a.invocationId;d.headers.set("X-OmniRoute-Combo-Trace",c)}';
  const patched = patchComboRunCooldown(source);
  assert.match(patched, /a=globalThis\.__popotRunCooldown\(a\)/);
  assert.match(patched, /a\.finishRoute\?\.\(d\)/);
  assert.equal(patchComboRunCooldown(patched), patched);
  assert.throws(() => patchComboRunCooldown(source.replace('d.headers.set', 'q.headers.set')), /Unsupported OmniRoute/);
  assert.throws(() => patchComboRunCooldown('async function changed(){}'), /Unsupported OmniRoute/);
});

test('fallback preserves the previous HTTP failure through the response headers', async () => {
  const {traceTargets} = await import('../ax_local/omniroute_run_cooldown.mjs');
  const traced = traceTargets({requestHeaders: {'x-popot-session-id': 'a'.repeat(16)},
    handleSingleModel: async (_, model) => new Response('{}', {status: model === 'one/model' ? 404 : 200})});
  await traced.handleSingleModel({}, 'one/model');
  const winner = await traced.handleSingleModel({}, 'two/model');
  traced.finishRoute(winner);
  assert.equal(winner.headers.get('X-Popot-Route-Reasons'), 'initial,http_404');
  assert.equal(winner.headers.get('X-Popot-Model'), 'two/model');
});

const comboSource = 'async function _(a){let b=a.combo?.traceInvocationId;const d=new Response();' +
  'd.headers.set("X-OmniRoute-Combo-Trace",b);return b}\nexport const combo = _;\n';

function chunkDirectory(t) {
  const root = mkdtempSync(join(tmpdir(), 'popot-combo-'));
  t.after(() => fs.rmSync(root, {recursive: true, force: true}));
  return root;
}

test('cooldown wraps only pinned gateway chunks and keeps requests without run headers unchanged', async t => {
  const root = chunkDirectory(t);
  writeFileSync(join(root, 'other.js'), 'export const other = true;');
  assert.throws(() => installRunCooldown(3, root), /module not found/);
  const path = join(root, 'combo.js');
  writeFileSync(path, comboSource);
  const hooks = installRunCooldown(3, root);
  t.after(() => { hooks.deregister(); delete globalThis.__popotRunCooldown; });
  const options = {combo: {traceInvocationId: 'expected'}};
  const policy = new RunCooldown(1);
  assert.equal(policy.wrap(options), options);
  assert.equal(policy.wrap({...options, requestHeaders: {'x-popot-run-id': 'a'.repeat(32)}}).combo, options.combo);
  assert.equal((await import(pathToFileURL(join(root, 'other.js')))).other, true);
  const loaded = await import(pathToFileURL(path));
  assert.equal(await loaded.combo(options), 'expected');
  const scoped = globalThis.__popotRunCooldown({...options, requestHeaders: headers('b'),
    handleSingleModel: async () => new Response(null, {status: 503})});
  assert.equal((await scoped.handleSingleModel({}, 'provider/first')).status, 503);
  assert.equal(scoped.isModelAvailable('provider/first'), false);
});
