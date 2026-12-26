import assert from 'node:assert/strict';
import test from 'node:test';
import { registerUiHooks } from './helpers/ui_harness.mjs';
import { mount, text } from './helpers/ui_react_stub.mjs';
import { tenantRuntime } from './helpers/provider_tenant_stub.mjs';

registerUiHooks();
const { default: MemoryActivity } = await import(new URL('../memory/ui/MemoryActivity.tsx', import.meta.url).href);

const flush = async () => {
  for (let i = 0; i < 5; i++) await new Promise((resolve) => setImmediate(resolve));
  return undefined;
};

function findComponent(node, name) {
  if (!node || typeof node !== 'object') return null;
  if (Array.isArray(node)) {
    for (const child of node) {
      const found = findComponent(child, name);
      if (found) return found;
    }
    return null;
  }
  if (node.type?.name === name) return node;
  return findComponent(node.children, name);
}

function snapshot(overrides = {}) {
  return {
    active: false, indexed: true, write: 'accepted', datasetId: 'ds1', project: 'project-1',
    document: 'doc.md', read: 'useful', chunks: 2,
    feedback: { state: 'completed', lessons: 1, documents: 1 },
    notes: [{ kind: 'preference', text: 'prefer concise answers' }],
    ...overrides,
  };
}

test('MemoryActivity renders empty state and all summary variants', async () => {
  tenantRuntime.cogniInstance = null;
  const empty = mount(MemoryActivity, { sessionId: 'session-1', history: null, refreshNonce: 0 });
  assert.equal(empty.effects[0](), undefined);
  assert.match(text(empty.tree), /Project memory/);
  assert.match(text(empty.tree), /Memory read · Not recorded/);

  tenantRuntime.cogniInstance = { fetch: async () => ({ ok: true, json: async () => snapshot() }) };
  const stored = mount(MemoryActivity, {
    sessionId: 'session-1',
    history: { memoryRead: 'history read', memoryWrite: 'history write', project: 'history-project',
      errors: ['boom'], taskErrors: [] },
    refreshNonce: 0,
  });
  stored.runEffects();
  await flush();
  stored.render();
  assert.match(text(stored.tree), /Stored notes/);
  assert.match(text(stored.tree), /Document · doc\.md/);
  assert.match(text(stored.tree), /Memory errors · boom/);
  stored.cleanup();

  tenantRuntime.cogniInstance = { fetch: async () => ({
    ok: true,
    json: async () => snapshot({ document: undefined, project: undefined, notes: [{ kind: 'note', text: 'x' }],
      feedback: { state: 'failed' } }),
  }) };
  const submitted = mount(MemoryActivity, {
    sessionId: 'session-1',
    history: { memoryRead: 'r', memoryWrite: 'w', errors: [], taskErrors: [] },
    refreshNonce: 0,
  });
  submitted.runEffects();
  await flush();
  submitted.render();
  assert.match(text(submitted.tree), /Notes submitted for storage/);
  assert.match(text(submitted.tree), /Cognee · ds1/);
  submitted.cleanup();

  tenantRuntime.cogniInstance = { fetch: async () => ({
    ok: true,
    json: async () => snapshot({ project: undefined, notes: [], document: undefined }),
  }) };
  const unavailable = mount(MemoryActivity, {
    sessionId: 'session-1',
    history: { memoryRead: 'r', memoryWrite: 'accepted', errors: [], taskErrors: [], reason: 'repeated_read_loop' },
    refreshNonce: 0,
  });
  unavailable.runEffects();
  await flush();
  unavailable.render();
  assert.match(text(unavailable.tree), /LOOP DETECTED/);
  assert.match(text(unavailable.tree), /Note details unavailable for this turn/);
  unavailable.cleanup();
});

test('MemoryActivity covers polling states, offline retry and abort paths', async () => {
  const originalNow = Date.now;
  const originalSetTimeout = globalThis.setTimeout;
  const originalClearTimeout = globalThis.clearTimeout;
  let now = 1000;
  Date.now = () => now;
  const scheduled = [];
  globalThis.setTimeout = (fn, ms) => {
    scheduled.push({ fn, ms });
    return scheduled.length;
  };
  globalThis.clearTimeout = () => {};
  try {
    const responses = [
      snapshot({ active: true, write: 'pending', feedback: undefined }),
      snapshot({ active: false, indexed: true, write: 'accepted', feedback: { state: 'running' } }),
      snapshot({ active: false, indexed: true, write: 'saving', feedback: { state: 'complete' } }),
    ];
    tenantRuntime.cogniInstance = {
      fetch: async () => ({ ok: true, json: async () => responses.shift() }),
    };
    const view = mount(MemoryActivity, { sessionId: 's 1', history: null, refreshNonce: 0 });
    view.runEffects();
    await flush();
    view.render();
    assert.match(text(view.tree), /Waiting for turn end/);
    assert.equal(scheduled.at(-1).ms, 2000);

    now = 2000;
    scheduled.shift().fn();
    await flush();
    view.render();
    assert.equal(scheduled.at(-1).ms, 5000);

    scheduled.shift().fn();
    await flush();
    view.render();
    view.cleanup();

    now = 3000;
    const accepted = [];
    tenantRuntime.cogniInstance = {
      fetch: async () => ({
        ok: true,
        json: async () => snapshot({ active: false, indexed: false, write: 'accepted', feedback: undefined }),
      }),
    };
    const waiting = mount(MemoryActivity, { sessionId: 's2', history: null, refreshNonce: 0 });
    waiting.runEffects();
    await flush();
    waiting.render();
    assert.equal(accepted.length, 0);
    waiting.cleanup();

    now = 10000;
    tenantRuntime.cogniInstance = { fetch: async () => ({ ok: false, json: async () => ({}) }) };
    const offline = mount(MemoryActivity, { sessionId: 's3', history: null, refreshNonce: 0 });
    offline.runEffects();
    await flush();
    offline.render();
    assert.match(text(offline.tree), /Live status unavailable/);
    offline.cleanup();

    let rejectFetch;
    now = 20000;
    tenantRuntime.cogniInstance = { fetch: () => new Promise((_, reject) => { rejectFetch = reject; }) };
    const late = mount(MemoryActivity, { sessionId: 's4', history: null, refreshNonce: 0 });
    late.runEffects();
    now += 60001;
    rejectFetch(new Error('late'));
    await flush();
    late.render();
    assert.match(text(late.tree), /Live status unavailable/);
    late.cleanup();

    let resolveFetch;
    tenantRuntime.cogniInstance = { fetch: () => new Promise((resolve) => { resolveFetch = resolve; }) };
    const aborted = mount(MemoryActivity, { sessionId: 's5', history: null, refreshNonce: 0 });
    aborted.runEffects();
    aborted.cleanup();
    resolveFetch({ ok: true, json: async () => snapshot() });
    await flush();
    aborted.render();
    assert.doesNotMatch(text(aborted.tree), /Stored notes/);

    let rejectAborted;
    tenantRuntime.cogniInstance = { fetch: () => new Promise((_, reject) => { rejectAborted = reject; }) };
    const abortedError = mount(MemoryActivity, { sessionId: 's6', history: null, refreshNonce: 0 });
    abortedError.runEffects();
    abortedError.cleanup();
    rejectAborted(new Error('aborted'));
    await flush();
    abortedError.render();
    assert.doesNotMatch(text(abortedError.tree), /Live status unavailable/);
  } finally {
    Date.now = originalNow;
    globalThis.setTimeout = originalSetTimeout;
    globalThis.clearTimeout = originalClearTimeout;
  }
});

test('MemoryActivity Inspector covers diagnostic branches and nested rating', async () => {
  const rating = { helpful: 2, unhelpful: 1, vote: 'helpful', outcomes: { helpful: 2, unhelpful: 'odd' } };
  const inspection = {
    mode: 'hybrid', fallback: 'vector_only', query: 'what happened?', elapsed_ms: 14, context_chars: 900,
    attempts: 4, with_memory: 2,
    results: [
      {
        action_match: 'read_file', rank: 1, id: 'id-1', retrieval: 'vector', decision: 'selected', text: 'long '.repeat(1100), chars: 5500,
        score: 0.123456, recorded_at: '2026-01-01', source: 'notes.md', warnings: ['stale'], mentioned: true, rating },
      { rank: 2, id: 'id-2', decision: 'duplicate', text: '', chars: 10 },
      { rank: 3, id: 'id-3', retrieval: '', decision: 'record_limit', text: 'short', chars: 5,
        warnings: [] },
      { rank: 4, id: 'id-4', retrieval: 'graph', decision: 'selected', text: 'plain recall', chars: 12,
        warnings: [] },
    ],
    requests: [
      { id: 'req-1', included: true, elapsed_ms: 12, response: 'r'.repeat(510), tools: ['search'], error: '' },
      { id: 'req-2', included: false, elapsed_ms: 5, response: 'short', tools: [], error: 'timeout' },
      { id: 'req-3', included: false, elapsed_ms: 1, response: '', tools: [], error: '' },
    ],
  };
  tenantRuntime.cogniInstance = { fetch: async () => ({ ok: true, json: async () => snapshot({ inspection }) }) };
  const view = mount(MemoryActivity, { sessionId: 'session-1', history: null, refreshNonce: 0 });
  view.runEffects();
  await flush();
  view.render();
  const inspectorElement = findComponent(view.tree, 'Inspector');
  assert.ok(inspectorElement);
  const inspector = mount(inspectorElement.type, inspectorElement.props);
  assert.match(text(inspector.tree), /Search mode/);
  assert.match(text(inspector.tree), /Showing the first and latest attempts/);
  assert.match(text(inspector.tree), /Passage ID found in a model response preview/);
  assert.match(text(inspector.tree), /Influence unknown/);

  const minimal = mount(inspectorElement.type, {
    sessionId: 'session-1',
    info: { mode: '', query: 'plain', context_chars: 0, attempts: 0, with_memory: 0, results: [], requests: [] },
  });
  assert.doesNotMatch(text(minimal.tree), /Search mode/);
  const modeOnly = mount(inspectorElement.type, {
    sessionId: 'session-1',
    info: { mode: 'direct', fallback: null, query: 'q', context_chars: 1, attempts: 1, with_memory: 1,
      results: [], requests: [{ id: 'r', included: true, elapsed_ms: 1, response: '', tools: [], error: '' }] },
  });
  assert.match(text(modeOnly.tree), /Search mode/);

  const ratingElement = findComponent(inspector.tree, 'Rating');
  assert.ok(ratingElement);
  tenantRuntime.cogniInstance = null;
  const ratingView = mount(ratingElement.type, ratingElement.props);
  assert.match(text(ratingView.tree), /Undo rating/);
  assert.match(text(ratingView.tree), /✓ Helpful/);
  ratingView.findAll('button').find((button) => text(button).includes('Unhelpful')).props.onClick();
  ratingView.cleanup();

  let resolveFetch;
  const fetchCalls = [];
  tenantRuntime.cogniInstance = {
    fetch: (url, init) => {
      fetchCalls.push({ url, init });
      return new Promise((resolve) => { resolveFetch = resolve; });
    },
  };
  const successView = mount(ratingElement.type, {
    sessionId: 'session-1', rank: 1, id: 'id-1',
    initial: { helpful: 0, unhelpful: 0, vote: null, outcomes: {} },
  });
  assert.doesNotMatch(text(successView.tree), /Undo rating/);
  const helpful = successView.findAll('button').find((button) => text(button).includes('Helpful'));
  helpful.props.onClick();
  successView.render();
  assert.ok(successView.findAll('button')[0].props.disabled);
  helpful.props.onClick();
  resolveFetch({ ok: true, json: async () => ({ helpful: 1, unhelpful: 0, vote: 'helpful', outcomes: { helpful: 1 } }) });
  await flush();
  successView.render();
  assert.match(text(successView.tree), /Undo rating/);
  assert.equal(fetchCalls[0].url, '/v1/popot/sessions/session-1/memory/rating');
  let resolveUndo;
  tenantRuntime.cogniInstance = { fetch: () => new Promise((resolve) => { resolveUndo = resolve; }) };
  successView.render();
  const undo = successView.findAll('button').find((button) => text(button) === 'Undo rating');
  undo.props.onClick();
  resolveUndo({ ok: true, json: async () => ({ helpful: 0, unhelpful: 0, vote: null, outcomes: {} }) });
  await flush();
  successView.render();
  assert.doesNotMatch(text(successView.tree), /Undo rating/);

  tenantRuntime.cogniInstance = { fetch: async () => ({ ok: false }) };
  const failureView = mount(ratingElement.type, {
    sessionId: 'session-1', rank: 1, id: 'id-1',
    initial: { helpful: 1, unhelpful: 0, vote: 'unhelpful', outcomes: { helpful: 1 } },
  });
  assert.match(text(failureView.tree), /✓ Unhelpful/);
  failureView.findAll('button').find((button) => text(button).includes('Unhelpful')).props.onClick();
  await flush();
  failureView.render();
  assert.match(text(failureView.tree), /Rating unconfirmed/);
  failureView.cleanup();
});
