import assert from 'node:assert/strict';
import test from 'node:test';
import { registerUiHooks } from './helpers/ui_harness.mjs';
import { mount, text } from './helpers/ui_react_stub.mjs';
import { tenantRuntime } from './helpers/provider_tenant_stub.mjs';

registerUiHooks();
const { default: WorkflowCard } = await import(new URL('../memory/ui/WorkflowCard.tsx', import.meta.url).href);

const flush = async () => {
  for (let i = 0; i < 5; i++) await new Promise((resolve) => setImmediate(resolve));
  return undefined;
};

let confirmResult = true;
globalThis.window = { confirm: () => confirmResult };

const originalCreateObjectURL = URL.createObjectURL;
const originalRevokeObjectURL = URL.revokeObjectURL;
const createdLinks = [];
const revoked = [];
const blobs = [];
let clickedLinks = 0;
globalThis.document = {
  createElement(tag) {
    const link = {
      tag, download: '', href: '',
      click() { clickedLinks++; },
    };
    createdLinks.push(link);
    return link;
  },
};
URL.createObjectURL = (blob) => {
  blobs.push(blob);
  return 'blob:workflow-test';
};
URL.revokeObjectURL = (url) => {
  revoked.push(url);
};

test.after(() => {
  URL.createObjectURL = originalCreateObjectURL;
  URL.revokeObjectURL = originalRevokeObjectURL;
  delete globalThis.document;
  delete globalThis.window;
});

function baseCard(overrides = {}) {
  return {
    traces: {},
    publications: [],
    run: 'run-1',
    root: 'root-1',
    rows: [{
      id: 'row-1', role: 'worker', profile: 'default', started: '2026-01-01T00:00:00Z', ended: '2026-01-01T00:00:10Z',
      status: 'done', errors: [], artifacts: [],
    }],
    current: true,
    canContinue: true,
    pending: false,
    requestFailed: false,
    ...overrides,
  };
}

async function load(card, props = {}) {
  tenantRuntime.cogniInstance = {
    fetch: async () => ({ status: 200, ok: true, json: async () => card }),
  };
  const view = mount(WorkflowCard, { sessionId: 's 1', refreshNonce: 0, ...props });
  view.runEffects();
  await flush();
  view.render();
  return view;
}

test('WorkflowCard renders cards, trace health, export backlog, rows and publications', async () => {
  const rich = baseCard({
    traces: { 'trace-1': { 'row-1': 2, 'row-2': 0 } },
    models: {},
    export: { backlog: 4, quarantined: 2, lastSuccess: '2026-01-01T00:00:00Z',
      lastErrors: { timeout: 1 } },
    publications: [
      { id: 'pub-1', repo: 'org/repo', action: 'merge', target: 'main', sha: 'abc', digest: 'd1',
        state: 'pending_approval' },
      { id: 'pub-2', repo: 'org/repo', action: 'push', target: 'main', sha: 'def', state: 'unknown' },
      { id: 'pub-3', repo: 'org/repo', action: 'push', target: 'dev', sha: 'ghi', state: 'done' },
    ],
    rows: [
      { id: 'row-1', role: 'worker', profile: 'default', started: '2026-01-01T00:00:00Z',
        ended: '2026-01-01T00:00:10Z', status: 'done', reason: 'repeated_read_loop',
        errors: ['loop error'], artifacts: [{ name: 'report.txt', sha256: 'abc123' }], action: 'resume' },
      { id: 'row-2', role: 'reviewer', profile: 'review', started: '2026-01-01T00:00:00Z',
        status: 'done', reason: 'done', errors: [], artifacts: [], action: 'collect' },
    ],
  });
  const view = await load(rich, {
    trace: 'trace-1',
    sample: { counts: { 'row-1': 1, 'row-2': 0 }, agents: ['row-1', 'row-2'] },
    models: { 'row-1': ['gpt', 'claude'], 'row-2': [] },
  });
  assert.match(text(view.tree), /Workflow · 2 agents/);
  assert.match(text(view.tree), /Trace completeness/);
  assert.match(text(view.tree), /AX and Phoenix counts differ/);
  assert.match(text(view.tree), /Export backlog · 4/);
  assert.match(text(view.tree), /Quarantined · 2/);
  assert.match(text(view.tree), /Last export pass · timeout × 1/);
  assert.match(text(view.tree), /Publication journal \(3\)/);
  assert.match(text(view.tree), /Change digest · d1/);
  assert.match(text(view.tree), /Verify remote state before retrying/);
  assert.match(text(view.tree), /Approve this revision/);
  assert.match(text(view.tree), /LOOP DETECTED · Unchanged reads/);
  assert.match(text(view.tree), /gpt, claude/);
  assert.match(text(view.tree), /review \(profile\)/);
  assert.match(text(view.tree), /Sandbox retained/);
  assert.match(text(view.tree), /Collect the child report/);
  assert.match(text(view.tree), /Errors \(1\)/);
  assert.match(text(view.tree), /loop error/);
  assert.match(text(view.tree), /report\.txt · row-1/);
  assert.match(text(view.tree), /Continue/);
  assert.match(text(view.tree), /Grafana/);
  view.cleanup();

  const previous = await load(baseCard({
    current: false,
    traces: { 'trace-2': { 'row-1': 1 } },
    export: { backlog: 0, quarantined: 0 },
    rows: [{ id: 'row-1', role: 'worker', profile: 'default', started: '2026-01-01T00:00:00Z',
      status: 'done', errors: [], artifacts: [], action: 'replace' }],
    pending: true,
  }), { trace: 'trace-2', sample: { counts: { 'row-1': 2 }, agents: ['row-1'] } });
  assert.match(text(previous.tree), /Previous workflow/);
  assert.match(text(previous.tree), /AX and Phoenix counts differ/);
  assert.match(text(previous.tree), /None since API start/);
  assert.match(text(previous.tree), /Sandbox unavailable/);
  assert.match(text(previous.tree), /Starting continuation…/);
  previous.cleanup();

  const noTraces = await load(baseCard({
    current: false,
    traces: { 'trace-9': { 'row-1': 1 } },
    publications: undefined,
    export: undefined,
    requestFailed: true,
    canContinue: false,
    rows: [{ id: 'row-1', role: 'worker', profile: 'default', started: '2026-01-01T00:00:00Z',
      status: 'done', errors: [], artifacts: [] }],
  }), { trace: 'trace-x' });
  assert.match(text(noTraces.tree), /AX has records for this run\. Matching Phoenix trace unavailable\./);
  assert.match(text(noTraces.tree), /Continuation failed\. Check AX before retrying\./);
  noTraces.cleanup();

  const continued = await load(baseCard({
    traces: {},
    publications: [],
    records: [],
    rows: [{ id: 'row-1', role: 'worker', profile: 'default', started: '2026-01-01T00:00:00Z',
      status: 'done', errors: [], artifacts: [] }],
    continuedBy: 'run-2',
    canContinue: false,
  }));
  assert.match(text(continued.tree), /Trace completeness unknown/);
  assert.match(text(continued.tree), /Continued in run run-2/);
  continued.cleanup();

  const noTraceData = await load(baseCard({
    traces: undefined,
    publications: [],
    rows: [{ id: 'row-1', role: 'worker', profile: 'default', started: '2026-01-01T00:00:00Z',
      status: 'done', errors: [], artifacts: [] }],
  }), { trace: 'trace-1' });
  assert.match(text(noTraceData.tree), /Trace completeness unknown/);
  noTraceData.cleanup();

  const missingRowsStatus = baseCard({ pending: false, rows: [] });
  tenantRuntime.cogniInstance = {
    fetch: async () => ({ status: 200, ok: true, json: async () => missingRowsStatus }),
  };
  const noRows = mount(WorkflowCard, { sessionId: 's 1', refreshNonce: 0 });
  noRows.runEffects();
  await flush();
  noRows.cleanup();
});

test('WorkflowCard effect covers polling, 404, error and abort branches', async () => {
  tenantRuntime.cogniInstance = null;
  const idle = mount(WorkflowCard, { sessionId: 's1', refreshNonce: 0 });
  assert.equal(idle.effects[0](), undefined);

  const originalSetTimeout = globalThis.setTimeout;
  const originalClearTimeout = globalThis.clearTimeout;
  const scheduled = [];
  globalThis.setTimeout = (fn, ms) => {
    scheduled.push({ fn, ms });
    return scheduled.length;
  };
  globalThis.clearTimeout = () => {};
  try {
    tenantRuntime.cogniInstance = {
      fetch: async () => ({ status: 404, ok: false }),
    };
    const notFound = mount(WorkflowCard, { sessionId: 's1', refreshNonce: 0 });
    notFound.runEffects();
    await flush();
    notFound.render();
    assert.equal(notFound.tree, null);
    notFound.cleanup();

    tenantRuntime.cogniInstance = { fetch: async () => ({ status: 500, ok: false }) };
    const failed = mount(WorkflowCard, { sessionId: 's1', refreshNonce: 0 });
    failed.runEffects();
    await flush();
    failed.render();
    assert.match(text(failed.tree), /AX workflow unavailable/);
    failed.cleanup();

    tenantRuntime.cogniInstance = { fetch: async () => { throw new Error('down'); } };
    const crashed = mount(WorkflowCard, { sessionId: 's1', refreshNonce: 0 });
    crashed.runEffects();
    await flush();
    crashed.render();
    assert.match(text(crashed.tree), /AX workflow unavailable/);
    crashed.cleanup();

    let resolvePending;
    tenantRuntime.cogniInstance = { fetch: () => new Promise((resolve) => { resolvePending = resolve; }) };
    const pending = mount(WorkflowCard, { sessionId: 's1', refreshNonce: 0 });
    pending.runEffects();
    resolvePending({ status: 200, ok: true, json: async () => baseCard({ pending: true }) });
    await flush();
    assert.equal(scheduled.at(-1).ms, 5000);
    pending.render();
    assert.match(text(pending.tree), /Starting continuation/);
    pending.cleanup();

    tenantRuntime.cogniInstance = {
      fetch: async () => ({ status: 200, ok: true, json: async () => baseCard({
        pending: false, rows: [{ id: 'row-1', role: 'worker', profile: 'default',
          started: '2026-01-01T00:00:00Z', status: 'running', errors: [], artifacts: [] }],
      }) }),
    };
    const running = mount(WorkflowCard, { sessionId: 's1', refreshNonce: 0 });
    running.runEffects();
    await flush();
    running.cleanup();

    tenantRuntime.cogniInstance = {
      fetch: async () => ({ status: 200, ok: true, json: async () => baseCard({ pending: false }) }),
    };
    const done = mount(WorkflowCard, { sessionId: 's1', refreshNonce: 0 });
    done.runEffects();
    await flush();
    done.cleanup();

    tenantRuntime.cogniInstance = {
      fetch: async () => ({
        status: 200, ok: true, json: async () => baseCard({
          pending: false, rows: [{ id: 'row-1', role: 'worker', profile: 'default',
            started: '2026-01-01T00:00:00Z', status: 'done', errors: [], artifacts: [] }],
        }),
      }),
    };
    const stopped = mount(WorkflowCard, { sessionId: 's1', refreshNonce: 0 });
    stopped.runEffects();
    await flush();
    stopped.cleanup();

    let resolve404;
    tenantRuntime.cogniInstance = { fetch: () => new Promise((resolve) => { resolve404 = resolve; }) };
    const aborted404 = mount(WorkflowCard, { sessionId: 's1', refreshNonce: 0 });
    aborted404.runEffects();
    aborted404.cleanup();
    resolve404({ status: 404, ok: false });
    await flush();
    aborted404.render();
    assert.equal(aborted404.tree, null);

    let resolveSuccess;
    tenantRuntime.cogniInstance = { fetch: () => new Promise((resolve) => { resolveSuccess = resolve; }) };
    const abortedSuccess = mount(WorkflowCard, { sessionId: 's1', refreshNonce: 0 });
    abortedSuccess.runEffects();
    abortedSuccess.cleanup();
    resolveSuccess({ status: 200, ok: true, json: async () => baseCard() });
    await flush();
    abortedSuccess.render();
    assert.equal(abortedSuccess.tree, null);

    let rejectAborted;
    tenantRuntime.cogniInstance = { fetch: () => new Promise((_, reject) => { rejectAborted = reject; }) };
    const abortedError = mount(WorkflowCard, { sessionId: 's1', refreshNonce: 0 });
    abortedError.runEffects();
    abortedError.cleanup();
    rejectAborted(new Error('late'));
    await flush();
    abortedError.render();
    assert.equal(abortedError.tree, null);
  } finally {
    globalThis.setTimeout = originalSetTimeout;
    globalThis.clearTimeout = originalClearTimeout;
  }
});

test('WorkflowCard resume, approve and download cover guards and outcomes', async () => {
  tenantRuntime.cogniInstance = {
    fetch: async () => ({ status: 200, ok: true, json: async () => baseCard() }),
  };
  const view = mount(WorkflowCard, { sessionId: 's 1', refreshNonce: 0 });
  view.runEffects();
  await flush();
  view.render();

  let handler = async () => ({ status: 202, ok: true });
  const cogni = { fetch: (...args) => handler(...args) };
  tenantRuntime.cogniInstance = cogni;
  view.render();

  confirmResult = false;
  await view.findAll('button').find((button) => text(button) === 'Continue').props.onClick();
  confirmResult = true;
  await view.findAll('button').find((button) => text(button) === 'Continue').props.onClick();
  view.render();
  assert.match(text(view.tree), /Continuation requested\./);

  handler = async () => ({ status: 409, ok: false });
  await view.findAll('button').find((button) => text(button) === 'Continue').props.onClick();
  view.render();
  assert.match(text(view.tree), /Request rejected\. Check the current run\./);

  handler = async () => { throw new Error('offline'); };
  await view.findAll('button').find((button) => text(button) === 'Continue').props.onClick();
  view.render();
  assert.match(text(view.tree), /Request status unknown\. Check the current run before retrying\./);

  let resolveContinue;
  handler = () => new Promise((resolve) => { resolveContinue = resolve; });
  const pendingClick = view.findAll('button').find((button) => text(button) === 'Continue').props.onClick();
  view.render();
  assert.equal(view.findAll('button').find((button) => text(button) === 'Continue').props.disabled, true);
  await view.findAll('button').find((button) => text(button) === 'Continue').props.onClick();
  resolveContinue({ status: 202, ok: true });
  await pendingClick;
  view.render();

  tenantRuntime.cogniInstance = null;
  view.render();
  await view.findAll('button').find((button) => text(button) === 'Continue').props.onClick();
  tenantRuntime.cogniInstance = cogni;
  view.render();

  const rich = baseCard({
    publications: [
      { id: 'pub-1', repo: 'org/repo', action: 'push', target: 'main', sha: 'abc', digest: 'digest-1',
        state: 'pending_approval' },
      { id: 'pub-2', repo: 'org/repo', action: 'push', target: 'dev', sha: 'def', state: 'pending_approval' },
    ],
    rows: [{ id: 'row-1', role: 'worker', profile: 'default', started: '2026-01-01T00:00:00Z',
      status: 'done', errors: [], artifacts: [{ name: 'file.txt', sha256: 'sha-1' }] }],
  });
  handler = async (url, init) => {
    if (url.endsWith('/workflow')) return { status: 200, ok: true, json: async () => rich };
    return { status: 202, ok: true };
  };
  const actions = mount(WorkflowCard, { sessionId: 's 1', refreshNonce: 0 });
  actions.runEffects();
  await flush();
  actions.render();
  confirmResult = false;
  await actions.findAll('button').find((button) => text(button) === 'Approve this revision').props.onClick();
  const approveButtons = actions.findAll('button').filter((button) => text(button) === 'Approve this revision');
  await approveButtons.at(-1).props.onClick();
  confirmResult = true;
  handler = async () => ({ status: 200, ok: true });
  await actions.findAll('button').find((button) => text(button) === 'Approve this revision').props.onClick();
  actions.render();
  assert.match(text(actions.tree), /Publication approved\. Continue when ready\./);

  handler = async () => ({ status: 409, ok: false });
  await actions.findAll('button').find((button) => text(button) === 'Approve this revision').props.onClick();
  actions.render();
  assert.match(text(actions.tree), /Approval rejected\. Check the current run\./);

  handler = async () => { throw new Error('offline'); };
  await actions.findAll('button').find((button) => text(button) === 'Approve this revision').props.onClick();
  actions.render();
  assert.match(text(actions.tree), /Approval status unknown\. Refresh before continuing\./);

  let resolveApprove;
  handler = () => new Promise((resolve) => { resolveApprove = resolve; });
  const firstApprove = actions.findAll('button').find((button) => text(button) === 'Approve this revision');
  const pendingApprove = firstApprove.props.onClick();
  actions.render();
  await actions.findAll('button').find((button) => text(button) === 'Approve this revision').props.onClick();
  resolveApprove({ status: 200, ok: true });
  await pendingApprove;
  actions.render();

  tenantRuntime.cogniInstance = null;
  actions.render();
  await actions.findAll('button').find((button) => text(button) === 'Approve this revision').props.onClick();
  tenantRuntime.cogniInstance = cogni;
  actions.render();

  const originalSetTimeout = globalThis.setTimeout;
  const originalClearTimeout = globalThis.clearTimeout;
  const timers = [];
  globalThis.setTimeout = (fn, ms) => {
    timers.push(fn);
    return timers.length;
  };
  globalThis.clearTimeout = () => {};
  try {
    let artifactHandler = async () => ({ status: 200, ok: true, json: async () => ({
      encoding: 'base64', content: 'QQ==',
    }) });
    handler = (url, init) => artifactHandler(url, init);
    await actions.findAll('button').find((button) => text(button).includes('file.txt')).props.onClick();
    assert.equal(clickedLinks, 1);
    assert.equal(createdLinks[0].download, 'file.txt');
    assert.equal(createdLinks[0].href, 'blob:workflow-test');
    await blobs[0].text().then((value) => assert.equal(value, 'A'));
    timers.shift()();
    assert.deepEqual(revoked, ['blob:workflow-test']);

    const originalCodePointAt = String.prototype.codePointAt;
    String.prototype.codePointAt = () => undefined;
    try {
      await actions.findAll('button').find((button) => text(button).includes('file.txt')).props.onClick();
    } finally {
      String.prototype.codePointAt = originalCodePointAt;
    }
    assert.equal(blobs.at(-1).size, 1);

    artifactHandler = async () => ({ status: 200, ok: true, json: async () => ({ content: 'plain text' }) });
    await actions.findAll('button').find((button) => text(button).includes('file.txt')).props.onClick();
    assert.equal(blobs.at(-1).size, 10);

    artifactHandler = async () => ({ status: 404, ok: false });
    await actions.findAll('button').find((button) => text(button).includes('file.txt')).props.onClick();
    actions.render();
    assert.match(text(actions.tree), /Artifact unavailable\./);

    artifactHandler = async () => { throw new Error('offline'); };
    await actions.findAll('button').find((button) => text(button).includes('file.txt')).props.onClick();
    actions.render();
    assert.match(text(actions.tree), /Artifact unavailable\./);

    tenantRuntime.cogniInstance = null;
    actions.render();
    await actions.findAll('button').find((button) => text(button).includes('file.txt')).props.onClick();
  } finally {
    globalThis.setTimeout = originalSetTimeout;
    globalThis.clearTimeout = originalClearTimeout;
  }
});
