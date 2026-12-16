import fs, {mkdtempSync, writeFileSync} from 'node:fs';
import {once} from 'node:events';
import {createServer} from 'node:http';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';
import assert from 'node:assert/strict';
import {test} from 'node:test';
import {RunCooldown, installRunCooldown, patchComboRunCooldown, traceTargets} from '../ax_local/omniroute_run_cooldown.mjs';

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

test('a combo skipped before dispatch reports the earliest known run cooldown', async () => {
  const f = fixture();
  await f.dispatch();
  f.advance(10000);
  const failSecond = f.policy.wrap({...f.options, handleSingleModel: async () => new Response('{}', {status: 429})});
  await failSecond.handleSingleModel({}, 'provider/second');
  f.advance(45500);

  const scoped = f.policy.wrap(f.options);
  assert.equal(await scoped.isModelAvailable('provider/first'), false);
  assert.equal(await scoped.isModelAvailable('provider/second'), false);
  const unavailable = new Response('{}', {status: 503});
  scoped.finishRoute?.(unavailable);
  assert.equal(unavailable.headers.get('Retry-After'), '255');

  const mixed = f.policy.wrap({...f.options, isModelAvailable: () => false});
  assert.equal(await mixed.isModelAvailable('provider/first'), false);
  assert.equal(await mixed.isModelAvailable('provider/other'), false);
  const mixedFailure = new Response('{}', {status: 503});
  mixed.finishRoute?.(mixedFailure);
  assert.equal(mixedFailure.headers.get('Retry-After'), '255');

  const nativeOnly = f.policy.wrap({...f.options, isModelAvailable: () => false});
  assert.equal(await nativeOnly.isModelAvailable('provider/other'), false);
  const nativeFailure = new Response('{}', {status: 503});
  nativeOnly.finishRoute?.(nativeFailure);
  assert.equal(nativeFailure.headers.get('Retry-After'), null);

  const dispatched = f.policy.wrap(f.options);
  assert.equal(await dispatched.isModelAvailable('provider/first'), false);
  await dispatched.handleSingleModel({}, 'provider/other');
  const dispatchFailure = new Response('{}', {status: 503});
  dispatched.finishRoute?.(dispatchFailure);
  assert.equal(dispatchFailure.headers.get('Retry-After'), null);
});

test('finishRoute runs the wrapped router before adding a cooldown Retry-After', async () => {
  const f = fixture();
  await f.dispatch();
  f.advance(45500);
  const forwarded = [];
  const scoped = f.policy.wrap({...f.options, finishRoute: response => forwarded.push(response)});
  assert.equal(await scoped.isModelAvailable('provider/first'), false);
  const unavailable = new Response('{}', {status: 503});
  scoped.finishRoute?.(unavailable);
  assert.deepEqual(forwarded, [unavailable]);
  assert.equal(unavailable.headers.get('Retry-After'), '255');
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
  const traced = traceTargets({requestHeaders: {'x-popot-session-id': 'a'.repeat(16)},
    handleSingleModel: async (_, model) => new Response('{}', {status: model === 'one/model' ? 404 : 200})});
  await traced.handleSingleModel({}, 'one/model');
  const winner = await traced.handleSingleModel({}, 'two/model');
  traced.finishRoute(winner);
  assert.equal(winner.headers.get('X-Popot-Route-Reasons'), 'initial,http_404');
  assert.equal(winner.headers.get('X-Popot-Model'), 'two/model');
});

test('route tracing keeps streamed bodies and records provider timeouts', async () => {
  const traced = traceTargets({requestHeaders: {'x-popot-session-id': 'a'.repeat(16)},
    handleSingleModel: async (_, model) => {
      if (model === 'one/model') throw new DOMException('Provider timeout', 'TimeoutError');
      return fetch('data:text/plain,answer');
    }});
  await assert.rejects(traced.handleSingleModel({}, 'one/model'), {name: 'TimeoutError'});
  const response = await traced.handleSingleModel({}, 'two/model');
  traced.finishRoute(response);
  assert.equal(response.headers.get('X-Popot-Model'), 'two/model');
  assert.equal(response.headers.get('X-Popot-Route-Reasons'), 'initial,timeout');
  assert.equal(await response.text(), 'answer');
});

test('missing route observer leaves the completion untouched', async t => {
  let logged;
  const warning = new Promise(resolve => { logged = resolve; });
  t.mock.method(console, 'warn', logged);
  const traced = traceTargets({
    requestHeaders: {'x-popot-session-id': 'a'.repeat(16), 'x-popot-route-ticket': 't'.repeat(32)},
    handleSingleModel: async () => new Response('answer'),
  }, join(chunkDirectory(t), 'missing.sock'));
  assert.equal(await (await traced.handleSingleModel({}, 'one/model')).text(), 'answer');
  await warning;
});

test('route notifications reach the private socket before generation finishes', async t => {
  const socketPath = join(chunkDirectory(t), 'routes.sock');
  const reports = t.mock.fn();
  const server = createServer((request, response) => {
    reports(request.method, request.url, request.headers['x-popot-route-ticket'],
      request.headers['x-popot-route-index'], request.headers['x-popot-model'],
      request.headers['x-popot-route-reason']);
    response.writeHead(204).end();
    server.emit('reported');
  });
  t.after(() => server.close());
  server.listen(socketPath);
  await once(server, 'listening');
  t.mock.method(globalThis, 'fetch', async () => { throw new Error('unexpected network request'); });
  const ticket = 't'.repeat(32);
  const traced = traceTargets({
    requestHeaders: {'x-popot-session-id': 'a'.repeat(16), 'x-popot-route-ticket': ticket},
    handleSingleModel: async (_, model) => {
      if (model === 'one/model') return new Response(null, {status: 503});
      const signal = AbortSignal.timeout(1000);
      while (reports.mock.callCount() < 2) await once(server, 'reported', {signal});
      return new Response(null, {status: 200});
    },
  }, socketPath);
  await traced.handleSingleModel({}, 'one/model');
  await traced.handleSingleModel({}, 'two/model');
  assert.deepEqual(reports.mock.calls.map(call => call.arguments), [
    ['POST', '/internal/model-route', ticket, '1', 'one/model', 'initial'],
    ['POST', '/internal/model-route', ticket, '2', 'two/model', 'http_503'],
  ]);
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

  const sophea = 'sophea/qwen4-35b-a3b:free';
  const body = {reasoning_effort: 'high', max_tokens: 8192, tools: []};
  const target = {connectionId: 'connection'};
  const dispatch = t.mock.fn(async () => new Response(null, {status: 200}));
  const compatible = globalThis.__popotRunCooldown({handleSingleModel: dispatch});
  await compatible.handleSingleModel(body, sophea, target);
  await compatible.handleSingleModel(body, 'sophea/qwen4-max:free', target);
  await compatible.handleSingleModel(body, 'nvidia/backup', target);
  assert.deepEqual(dispatch.mock.calls.map(call => call.arguments), [
    [{max_tokens: 8192, tools: []}, sophea, target],
    [body, 'sophea/qwen4-max:free', target],
    [body, 'nvidia/backup', target],
  ]);
  assert.equal(body.reasoning_effort, 'high');
});

test('route trace leaves unrecognized models alone and bounds displayed attempts', async () => {
  const dispatched = [];
  const traced = traceTargets({
    requestHeaders: {'x-popot-session-id': 'a'.repeat(16)},
    handleSingleModel: async (_, model) => {
      dispatched.push(model);
      return new Response(null, {status: 200});
    },
  }, '/tmp/unused-route-observer.sock');
  const unrecognized = await traced.handleSingleModel({}, 'alias');
  assert.equal(unrecognized.headers.get('X-Popot-Model'), null);
  const successful = Array.from({length: 13}, (_, index) => 'provider/leaf-' + index);
  let finalResponse;
  for (const model of successful) finalResponse = await traced.handleSingleModel({}, model);
  await traced.handleSingleModel({}, successful.at(-1));
  traced.finishRoute(finalResponse);
  assert.equal(finalResponse.headers.get('X-Popot-Route-Index'), '2');
  assert.deepEqual(finalResponse.headers.get('X-Popot-Route').split(','), successful.slice(1));
  assert.deepEqual(dispatched, ['alias', ...successful, successful.at(-1)]);
});

test('route trace handles rejected dispatches and does not clone an error response', async () => {
  const traced = traceTargets({
    requestHeaders: {'x-popot-session-id': 'a'.repeat(16), 'x-popot-route-ticket': 'invalid'},
    handleSingleModel: async (_, model) => {
      switch (model) {
        case 'provider/canceled': throw new DOMException('Canceled', 'AbortError');
        case 'provider/unknown': throw new Error('Upstream error');
        default: return Response.error();
      }
    },
  });
  await assert.rejects(traced.handleSingleModel({}, 'provider/canceled'), {name: 'AbortError'});
  await assert.rejects(traced.handleSingleModel({}, 'provider/unknown'), /Upstream error/);
  await assert.rejects(traced.handleSingleModel({}, 'provider/error'), TypeError);
  const response = new Response(null);
  traced.finishRoute(response);
  assert.equal(response.headers.get('X-Popot-Route-Reasons'), 'initial,aborted,upstream_error');
});
