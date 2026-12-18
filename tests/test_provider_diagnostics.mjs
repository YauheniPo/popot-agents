import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { registerHooks, stripTypeScriptTypes } from 'node:module';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { Fragment, runtime as reactRuntime } from './helpers/provider_react_stub.mjs';
import { tenantRuntime } from './helpers/provider_tenant_stub.mjs';

const reactStubUrl = new URL('./helpers/provider_react_stub.mjs', import.meta.url).href;
const tenantStubUrl = new URL('./helpers/provider_tenant_stub.mjs', import.meta.url).href;
const diagnosticsUrl = new URL('../memory/ui/ProviderDiagnostics.tsx', import.meta.url).href;
const sessionDiagnosticsUrl = new URL('../memory/ui/sessionDiagnostics.ts', import.meta.url).href;

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === 'react') return { url: reactStubUrl, shortCircuit: true };
    if (specifier === '@/modules/tenant/TenantProvider') return { url: tenantStubUrl, shortCircuit: true };
    if (specifier === './WorkflowCard' && context.parentURL === diagnosticsUrl) {
      return { url: 'data:text/javascript,export default "WorkflowCard"', shortCircuit: true };
    }
    if (specifier === './sessionDiagnostics' && context.parentURL === diagnosticsUrl) {
      return { url: sessionDiagnosticsUrl, shortCircuit: true };
    }
    return nextResolve(specifier, context);
  },
  load(url, context, nextLoad) {
    if (url === diagnosticsUrl) {
      const source = readFileSync(fileURLToPath(url), 'utf8');
      return { format: 'module', source: stripTypeScriptTypes(source, { mode: 'strip' }), shortCircuit: true };
    }
    return nextLoad(url, context);
  },
});

const { default: ProviderDiagnostics } = await import(diagnosticsUrl);
const props = { sessionId: 'popot-1', refreshNonce: 0, unknown502: false };

function render(overrides = {}) {
  reactRuntime.beginRender();
  return ProviderDiagnostics({ ...props, ...overrides });
}

function runEffect() {
  return reactRuntime.effects[0]();
}

function flush() {
  return new Promise((resolve) => setImmediate(resolve));
}

function reset(cogniInstance) {
  reactRuntime.reset();
  tenantRuntime.cogniInstance = cogniInstance;
}

function text(node) {
  if (node === null || node === undefined || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(text).join('');
  if (node.type === Fragment) return node.children.map(text).join('');
  return node.children.map(text).join('');
}

function find(node, type) {
  if (!node || typeof node !== 'object') return [];
  if (Array.isArray(node)) return node.flatMap((child) => find(child, type));
  const current = node.type === type ? [node] : [];
  return current.concat((node.children ?? []).flatMap((child) => find(child, type)));
}

test('renders nothing without a cogni instance', () => {
  reset(null);
  assert.equal(render(), null);
  assert.equal(runEffect(), undefined);
  assert.equal(render(), null);
});

test('renders provider failures, truncation, and the Phoenix trace link', async () => {
  const calls = [];
  reset({
    fetch: async (url, init) => {
      calls.push({ url, signal: init.signal });
      return {
        ok: true,
        json: async () => ({
          trace: 'trace/123', project: 'popot project', truncated: true,
          failures: [
            { host: 'api.example', kind: 'dns_error', count: 1, roles: ['planner'] },
            { host: null, kind: 'upstream_http_502', count: 2, roles: [] },
          ],
        }),
      };
    },
  });
  assert.equal(render({ sessionId: 'popot/1' }), null);
  const cleanup = runEffect();
  await flush();
  const tree = render({ sessionId: 'popot/1' });

  assert.equal(find(tree, 'WorkflowCard')[0].props.trace, 'trace/123');
  assert.equal(typeof cleanup, 'function');
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/v1/popot/sessions/popot%2F1/provider-diagnostics');
  assert.ok(calls[0].signal instanceof AbortSignal);
  const rendered = text(tree);
  assert.match(rendered, /Model request failures in this run/);
  assert.match(rendered, /DNS lookup failed/);
  assert.match(rendered, /Provider HTTP 502 · Cause unknown/);
  assert.match(rendered, /api\.example/);
  assert.match(rendered, / · 1 request/);
  assert.match(rendered, / · 2 requests/);
  assert.match(rendered, /planner/);
  assert.match(rendered, /Counts cover 4,096 sampled failures\./);
  const links = find(tree, 'a');
  assert.equal(links.length, 1);
  assert.equal(links[0].props.href,
    'http://127.0.0.1:6006/projects/popot%20project/traces/trace%2F123');
  assert.equal(links[0].props.target, '_blank');
  cleanup();
  assert.equal(calls[0].signal.aborted, true);
});

test('shows unknown 502 guidance when the report has no failures', async () => {
  reset({
    fetch: async () => ({
      ok: true,
      json: async () => ({ trace: 'trace-only', failures: [] }),
    }),
  });
  assert.equal(render({ unknown502: true }), null);
  runEffect();
  await flush();
  const tree = render({ unknown502: true });
  assert.match(text(tree), /HTTP 502 · Cause unknown/);
  assert.doesNotMatch(text(tree), /Model request failures/);
  assert.equal(find(tree, 'a').length, 0);
});

test('renders an empty report section without a trace or failures', async () => {
  reset({
    fetch: async () => ({
      ok: true,
      json: async () => ({ trace: null, project: 'unused', failures: [] }),
    }),
  });
  assert.equal(render(), null);
  runEffect();
  await flush();
  const tree = render();
  assert.equal(text(tree), '');
  assert.equal(find(tree, 'section').length, 1);
  assert.equal(find(tree, 'a').length, 0);
});

test('shows unavailable when the endpoint rejects the request', async () => {
  reset({ fetch: async () => ({ ok: false }) });
  assert.equal(render({ unknown502: true }), null);
  const cleanup = runEffect();
  await flush();
  const tree = render({ unknown502: true });
  const rendered = text(tree);
  assert.match(rendered, /Provider diagnostics unavailable/);
  assert.match(rendered, /HTTP 502 · Cause unknown/);
  assert.equal(find(tree, 'a').length, 0);
  cleanup();
});

test('ignores a successful response that arrives after unmount', async () => {
  let resolveJson;
  const json = new Promise((resolve) => { resolveJson = resolve; });
  reset({ fetch: async () => ({ ok: true, json: () => json }) });
  assert.equal(render(), null);
  const cleanup = runEffect();
  await Promise.resolve();
  await Promise.resolve();
  cleanup();
  resolveJson({ trace: null, failures: [] });
  await flush();
  assert.equal(render(), null);
});

test('ignores a failed request that arrives after unmount', async () => {
  let rejectFetch;
  const request = new Promise((resolve, reject) => { rejectFetch = reject; });
  reset({ fetch: () => request });
  assert.equal(render(), null);
  const cleanup = runEffect();
  cleanup();
  rejectFetch(new Error('network failure'));
  await flush();
  assert.equal(render(), null);
});

test('a linked worker observation shows only that worker and its MCP diagnostic', async () => {
  const calls = [];
  reset({
    fetch: async (url) => {
      calls.push(url);
      return {
        ok: true,
        json: async () => ({
          worker: 'a'.repeat(16), role: 'backend_engineer', parent: 'b'.repeat(16),
          origin: 'delegation', modelRequests: 0, trace: null, failures: [],
          mcp: { server: 'github', stage: 'discovery', ok: false, reason: 'timeout', attempt: 2 },
        }),
      };
    },
  });
  const observation = { sessionId: 'a'.repeat(16), at: 1770000000000 };
  render(observation);
  const cleanup = runEffect();
  await flush();
  const tree = render(observation);
  assert.deepEqual(calls, ['/v1/popot/sessions/aaaaaaaaaaaaaaaa/provider-diagnostics?at=1770000000000']);
  assert.equal(find(tree, 'WorkflowCard').length, 0);
  assert.match(text(tree), /Parent agent · bbbbbbbbbbbbbbbb/);
  assert.match(text(tree), /Model requests by this worker · 0/);
  assert.match(text(tree), /github · discovery · timeout · attempt 2/);
  cleanup();
});

test('renders worker history with missing origin, model count and successful MCP defaults', async () => {
  const workerId = 'c'.repeat(16);
  reset({
    fetch: async () => ({
      ok: true,
      json: async () => ({
        worker: workerId, role: 'backend_engineer',
        started: '2026-01-02T03:04:05Z', ended: '2026-01-02T03:05:06Z', outcome: 'completed',
        mcp: { ok: true, attempt: 1 }, trace: null, failures: [],
      }),
    }),
  });
  const observation = { sessionId: workerId, at: 1770000000000 };
  assert.equal(render(observation), null);
  const cleanup = runEffect();
  await flush();
  const tree = render(observation);
  const rendered = text(tree);
  assert.match(rendered, /Origin not recorded/);
  assert.match(rendered, /completed/);
  assert.match(rendered, /Model requests by this worker · Not recorded/);
  assert.match(rendered, /MCP · Stage not recorded · Succeeded · attempt 1/);
  cleanup();
});

test('labels worker failures at a timestamp and reports missing trace and MCP causes', async () => {
  reset({
    fetch: async () => ({
      ok: true,
      json: async () => ({
        mcp: { ok: false }, trace: null,
        failures: [{ host: 'worker.example', kind: 'dns_error', count: 2, roles: [] }],
      }),
    }),
  });
  const observation = { sessionId: 'd'.repeat(16), at: 1770000000000 };
  assert.equal(render(observation), null);
  const cleanup = runEffect();
  await flush();
  const tree = render(observation);
  const rendered = text(tree);
  assert.match(rendered, /No worker trace recorded at this time\./);
  assert.match(rendered, /Model request failures by this worker/);
  assert.match(rendered, /MCP · Stage not recorded · Cause not recorded/);
  assert.match(rendered, /2 requests/);
  cleanup();
});
