import assert from 'node:assert/strict';
import test from 'node:test';
import { registerUiHooks } from './helpers/ui_harness.mjs';
import { mount, text } from './helpers/ui_react_stub.mjs';
import { tenantRuntime } from './helpers/provider_tenant_stub.mjs';

registerUiHooks();
const { default: MemoryHealth } = await import(new URL('../memory/ui/MemoryHealth.tsx', import.meta.url).href);

const flush = async () => {
  for (let i = 0; i < 5; i++) await new Promise((resolve) => setImmediate(resolve));
  return undefined;
};

function report(overrides = {}) {
  return {
    checked: 1700000000,
    scheduled: 1700003600,
    projects: [{
      project: 'popot',
      dataset: 'ds1',
      counts: { disputed: 1, stale: 2, corrected: 3, archived: 1, total: 9, bad: null },
      review: { at: 1700000000, status: 'complete' },
      items: [{
        id: 'doc-1', revision: 1, status: 'disputed', reason: 'conflict', text: 'first text',
        replacement: 'new text', action: 'verify', history: [{ revision: 1, status: 'disputed',
          reason: 'conflict', action: 'verify', at: 1700000000, replacement: 'x' }],
      }, {
        id: 'doc-2', revision: 2, status: 'verified', reason: 'ok', text: 'second text',
        replacement: '', action: 'scan', history: [],
      }, {
        id: 'doc-3', revision: 3, status: 'archived', reason: 'old', text: 'third text',
        replacement: '', action: 'archive', history: [],
      }],
    }, {
      project: 'other', dataset: 'ds2', counts: { other: 0 }, review: null, items: [],
    }],
    ...overrides,
  };
}

test('MemoryHealth covers loading, report rendering, refresh and recheck controls', async () => {
  tenantRuntime.cogniInstance = null;
  const empty = mount(MemoryHealth);
  assert.equal(empty.effects[0](), undefined);
  assert.match(text(empty.tree), /Checking memory/);

  const calls = [];
  const reports = [report({ scheduled: 0 }), report({ scheduled: 1700003600 })];
  Object.assign(reports[0].projects[0], { notes: 2, nodes: 42 });
  Object.assign(reports[0].projects[1], { notes: 3, nodes: null });
  tenantRuntime.cogniInstance = {
    fetch: async (url, init) => {
      calls.push({ url, init });
      return { ok: true, json: async () => reports.shift() };
    },
  };
  const view = mount(MemoryHealth);
  view.runEffects();
  await flush();
  view.render();
  assert.equal(calls[0].url, '/v1/popot/memory-health');
  assert.match(text(view.tree), /Memory Health/);
  assert.match(text(view.tree), /5 AX notes · — indexed nodes/);
  assert.match(text(view.tree), /Pending/);
  assert.match(text(view.tree), /Graph review · complete/);
  assert.match(text(view.tree), /Sent to AX · new text/);

  const recheck = view.findAll('button').find((button) => text(button) === 'Recheck sources');
  recheck.props.onClick();
  view.render();
  view.runEffects();
  await flush();
  view.render();
  assert.equal(view.findAll('button').find((button) => text(button) === 'Recheck sources').props.disabled, false);
  assert.ok(calls.length >= 2);

  const decideCall = view.findAll('button').find((button) => text(button) === 'Approve original');
  const pending = decideCall.props.onClick();
  view.render();
  await flush();
  await pending;
  assert.ok(calls.some((call) => call.init?.method === 'POST'));

  const refresh = view.findAll('button').find((button) => text(button) === 'Refresh');
  assert.equal(refresh, undefined);
  const recheckAfterDecision = view.findAll('button').find((button) => text(button) === 'Recheck sources');
  recheckAfterDecision.props.onClick();
  view.render();
  await flush();
  view.cleanup();
});

test('MemoryHealth reports fetch and decision failures and aborted responses', async () => {
  tenantRuntime.cogniInstance = {
    fetch: async () => ({ ok: false }),
  };
  const failed = mount(MemoryHealth);
  failed.runEffects();
  await flush();
  failed.render();
  assert.match(text(failed.tree), /Could not check memory/);
  const refresh = failed.findAll('button').find((button) => text(button) === 'Refresh');
  refresh.props.onClick();
  failed.render();
  failed.cleanup();

  tenantRuntime.cogniInstance = {
    fetch: async () => ({ ok: false }),
  };
  const decisionFail = mount(MemoryHealth);
  decisionFail.runEffects();
  await flush();
  decisionFail.render();
  // Seed a data report through a successful refresh cycle so action buttons render.
  tenantRuntime.cogniInstance = {
    fetch: async () => ({ ok: true, json: async () => report() }),
  };
  decisionFail.render();
  decisionFail.runEffects();
  await flush();
  decisionFail.render();
  tenantRuntime.cogniInstance = {
    fetch: async () => ({ ok: false }),
  };
  decisionFail.render();
  const hold = decisionFail.findAll('button').find((button) => text(button) === 'Hold for review');
  await hold.props.onClick();
  decisionFail.render();
  assert.match(text(decisionFail.tree), /Decision unconfirmed/);

  tenantRuntime.cogniInstance = {
    fetch: async () => { throw new Error('offline'); },
  };
  decisionFail.render();
  const archive = decisionFail.findAll('button').find((button) => text(button) === 'Archive');
  await archive.props.onClick();
  decisionFail.render();
  assert.match(text(decisionFail.tree), /Decision unconfirmed/);
  decisionFail.cleanup();
});

test('MemoryHealth ignores responses after abort and guards missing tenant or busy state', async () => {
  let resolveFetch;
  const pending = new Promise((resolve) => { resolveFetch = resolve; });
  tenantRuntime.cogniInstance = { fetch: () => pending };
  const aborted = mount(MemoryHealth);
  aborted.runEffects();
  aborted.cleanup();
  resolveFetch({ ok: true, json: async () => report() });
  await flush();
  aborted.render();
  assert.match(text(aborted.tree), /Checking memory/);

  let rejectFetch;
  const rejecting = new Promise((_, reject) => { rejectFetch = reject; });
  tenantRuntime.cogniInstance = { fetch: () => rejecting };
  const abortedError = mount(MemoryHealth);
  abortedError.runEffects();
  abortedError.cleanup();
  rejectFetch(new Error('late'));
  await flush();
  abortedError.render();
  assert.match(text(abortedError.tree), /Checking memory/);

  tenantRuntime.cogniInstance = { fetch: async () => ({ ok: true, json: async () => report() }) };
  const guard = mount(MemoryHealth);
  guard.runEffects();
  await flush();
  guard.render();
  tenantRuntime.cogniInstance = null;
  guard.render();
  const approve = guard.findAll('button').find((button) => text(button) === 'Approve original');
  await approve.props.onClick();
  guard.render();

  tenantRuntime.cogniInstance = { fetch: async () => ({ ok: true, json: async () => report() }) };
  guard.render();
  const recheck = guard.findAll('button').find((button) => text(button) === 'Recheck sources');
  recheck.props.onClick();
  guard.render();
  const undo = guard.findAll('button').find((button) => text(button) === 'Undo decision');
  await undo.props.onClick();
  guard.cleanup();
});

test('MemoryHealth renders a clean report without pending reviews', async () => {
  tenantRuntime.cogniInstance = {
    fetch: async () => ({
      ok: true,
      json: async () => report({
        scheduled: 0,
        projects: [{ project: 'popot', dataset: 'ds1', notes: 6, nodes: 42, counts: { disputed: 0, stale: 0, corrected: 2,
          archived: 1, total: 3 }, review: null, items: [] }],
      }),
    }),
  };
  const view = mount(MemoryHealth);
  view.runEffects();
  await flush();
  view.render();
  assert.match(text(view.tree), /0 awaiting your decision/);
  assert.match(text(view.tree), /6 AX notes/);
  assert.match(text(view.tree), /42 indexed nodes/);
  assert.match(text(view.tree), /Pending/);
  view.cleanup();
});

test('MemoryHealth limits approval to the seven-day window and sends the displayed revision', async () => {
  const snapshot = report();
  const items = snapshot.projects[0].items;
  items[0].cleanup = {state: 'waiting', deadline: snapshot.checked + 1, reason: 'Potential duplicate'};
  items[1].cleanup = {state: 'waiting', deadline: snapshot.checked, reason: 'Expired'};
  items[2].cleanup = {state: 'approved', deadline: null, reason: 'Approved'};
  const decisions = [];
  tenantRuntime.cogniInstance = {
    fetch: async (url, init) => {
      if (init.method === 'POST') decisions.push(JSON.parse(init.body));
      return {ok: true, json: async () => snapshot};
    },
  };
  for (const [label, action] of [['Keep in memory', 'keep'], ['Approve deletion', 'approve_delete']]) {
    const view = mount(MemoryHealth);
    view.runEffects();
    await flush();
    view.render();
    assert.match(text(view.tree), /1 awaiting your decision/);
    assert.match(text(view.tree), /Deadline passed/);
    assert.match(text(view.tree), /Waiting for backup/);
    const buttons = view.findAll('button').filter(b => text(b) === label);
    assert.equal(buttons.length, 1);
    await buttons[0].props.onClick();
    assert.deepEqual(decisions.at(-1), {dataset: 'ds1', document: 'doc-1', revision: 1, action});
    view.cleanup();
  }
});

test('MemoryHealth checks timer reads and counts approvals with absent deadlines', async () => {
  let intervalCallback;
  const originalDocument = globalThis.document;
  const originalSetInterval = globalThis.setInterval;
  const originalClearInterval = globalThis.clearInterval;
  globalThis.document = { visibilityState: 'hidden' };
  globalThis.setInterval = (fn) => { intervalCallback = fn; return 99; };
  globalThis.clearInterval = () => {};
  try {
    const snapshot = report();
    snapshot.projects[0].items[0].cleanup = { state: 'waiting', deadline: null, reason: 'No deadline' };
    let reads = 0;
    tenantRuntime.cogniInstance = {
      fetch: async () => { reads += 1; return { ok: true, json: async () => snapshot }; },
    };
    const view = mount(MemoryHealth);
    view.runEffects();
    await flush();
    intervalCallback();
    assert.equal(reads, 1);
    globalThis.document.visibilityState = 'visible';
    intervalCallback();
    await flush();
    assert.equal(reads, 2);
    view.render();
    assert.match(text(view.tree), /0 awaiting your decision/);
    view.cleanup();
  } finally {
    if (originalDocument === undefined) delete globalThis.document;
    else globalThis.document = originalDocument;
    globalThis.setInterval = originalSetInterval;
    globalThis.clearInterval = originalClearInterval;
  }
});
