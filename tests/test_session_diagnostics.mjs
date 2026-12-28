import assert from 'node:assert/strict';
import test from 'node:test';
import { sessionDiagnostics, taskCounts } from '../memory/ui/sessionDiagnostics.ts';

test('AX turn outcome and memory health are independent, including historical turns', () => {
  const traces = [
    { origin_function: 'popot.backend_engineer.running', method_return_value: {outcome: 'running'} },
    { origin_function: 'popot.backend_engineer.failed', method_return_value: {
      outcome: 'partial', reason: 'work_budget_exhausted', memory_status: 'available', memory_errors: []
    } }
  ];
  assert.deepEqual(sessionDiagnostics(traces), {
    outcome: 'partial', reason: 'work_budget_exhausted', memory: 'available', errors: [], taskErrors: [],
    project: null, memoryRead: 'Not recorded', memoryWrite: 'Not recorded'
  });
  assert.equal(sessionDiagnostics(traces.slice(0, 1)), null);
  assert.equal(sessionDiagnostics([]), null);
  assert.equal(sessionDiagnostics([{ method_return_value: { outcome: 'completed' } }]), null);
  assert.equal(sessionDiagnostics([
    { origin_function: 'popot.planner.completed', method_return_value: null }
  ]), null);
  assert.equal(sessionDiagnostics([
    { origin_function: 'popot.planner.completed', method_return_value: [] }
  ]), null);
});

test('memory failures and missing legacy data remain distinguishable', () => {
  const end = info => ({ origin_function: 'popot.planner.completed', method_return_value: info });
  assert.equal(sessionDiagnostics([end({ outcome: 'completed' })]).memory, null);
  assert.deepEqual(sessionDiagnostics([end({ outcome: 'completed', reason: 'answer_returned',
    memory_status: 'degraded', memory_errors: ['memory.capture', false] })]).errors, ['memory.capture']);
});

test('show the recorded capture phase and exception together with separate AX findings', () => {
  const traces = [{ origin_function: 'popot.tools', method_return_value: {
    tool_batches: [[{ name: 'memory.capture', status: 'error', phase: 'summary', error_type: 'TimeoutError' }]]
  } }, { origin_function: 'popot.planner.failed', method_return_value: {
    reason: 'delegated_task_blocked', memory_status: 'degraded', memory_errors: ['memory.capture'],
    errors: ['Child has an unresolved finding']
  } }];
  const info = sessionDiagnostics(traces);
  assert.deepEqual(info.errors, ['memory.capture (summary, TimeoutError)']);
  assert.deepEqual(info.taskErrors, ['Child has an unresolved finding']);
});

test('malformed tool batches and steps are ignored while matching failures keep details', () => {
  const traces = [{ origin_function: 'popot.tools', method_return_value: { tool_batches: [
    [null, 'step', { name: 'memory.capture', status: 'ok' },
      { name: 42, status: 'error' }, { name: 'memory.other', status: 'error' }],
    [{ name: 'memory.capture', status: 'error' },
      { name: 'memory.search', status: 'error', phase: 'recall', error_type: 'ConnectionError' }]
  ] } }, { origin_function: 'popot.planner.failed', method_return_value: {
    memory_status: 'degraded', memory_errors: ['memory.capture', 'memory.search']
  } }];
  const info = sessionDiagnostics(traces);
  assert.deepEqual(info.errors, ['memory.capture', 'memory.search (recall, ConnectionError)']);
});

test('transport errors have distinct labels including a legacy 502 with no known cause', async () => {
  const { providerFailureLabel } = await import('../memory/ui/sessionDiagnostics.ts');
  assert.equal(providerFailureLabel('dns_error'), 'DNS lookup failed');
  assert.equal(providerFailureLabel('connection_closed'), 'Connection closed');
  assert.equal(providerFailureLabel('upstream_http_502'), 'Provider HTTP 502 · Cause unknown');
  assert.equal(providerFailureLabel('unknown_http_502'), 'HTTP 502 · Cause unknown');
  assert.equal(providerFailureLabel('upstream_http_500'), 'Provider HTTP 500');
  assert.equal(providerFailureLabel('unknown_http_418'), 'HTTP 418 · Cause unknown');
  assert.equal(providerFailureLabel('unexpected_kind'), 'Cause unknown');
});

test('the login return link accepts only a worker ID and valid observation time', async () => {
  const { workerObservation } = await import('../memory/ui/sessionDiagnostics.ts');
  assert.deepEqual(workerObservation('?worker=ed19b0d3f77aa0e7&at=1797102609447&next=https://example.com'),
    { id: 'ed19b0d3f77aa0e7', at: 1797102609447 });
  assert.equal(workerObservation('?worker=outside&at=1797102609447'), null);
  assert.equal(workerObservation('?worker=ed19b0d3f77aa0e7&at=Infinity'), null);
});

test('both local auth redirects preserve only the selected Sessions observation', async () => {
  const { localWorkerRedirect } = await import('../memory/ui/sessionDiagnostics.ts');
  const search = '?worker=ed19b0d3f77aa0e7&at=1797102609447';
  assert.equal(localWorkerRedirect('/local-login', {pathname: '/sessions', search}), '/local-login' + search);
  assert.equal(localWorkerRedirect('/', {pathname: '/local-login', search}), '/sessions' + search);
  assert.equal(localWorkerRedirect('/', {pathname: '/local-login', search: '?next=https://example.com'}), '/');
});

test('trace coverage flags per-worker gaps even when the overall sum agrees', async () => {
  const { traceCoverage } = await import('../memory/ui/sessionDiagnostics.ts');
  const expected = { planner: 80, backend: 1 };
  const observed = { counts: { planner: 79 }, agents: ['planner', 'backend'] };
  assert.match(traceCoverage(expected, observed), /79 of 81.*2 missing/);
  assert.match(traceCoverage(expected, { ...observed, counts: { planner: 81 } }), /1 missing.*1 extra/);
  assert.match(traceCoverage(expected, { ...observed, counts: expected }), /81 of 81.*matched/);
  assert.match(traceCoverage(expected, { ...observed, truncated: true }), /sample limit/);
  assert.match(traceCoverage({ planner: 79 }, observed, ['planner', 'backend']), /unknown.*AX counter/);
  assert.match(traceCoverage(undefined, observed), /unknown/i);
  assert.match(traceCoverage({ planner: 0 }, {counts:{}, agents:[]}), /1 missing agent/);
});

test('memory read and write report actual outcomes independently of session status', () => {
  function info(steps, end) {
    return sessionDiagnostics([
      { origin_function: 'popot.planner.running', method_return_value: { memories_saved: 0 } },
      { origin_function: 'popot.tools', method_return_value: {tool_batches: [steps]} },
      { origin_function: 'popot.planner.failed', method_return_value: end },
    ]);
  }
  const recall = {name: 'cognee.recall', status: 'success', recall_outcome: 'useful', chunks: 8};
  const failed = info([recall, {name: 'memory.capture', status: 'error', phase: 'summary'}],
    {memories_saved: 0, memory_errors: ['memory.capture']});
  assert.equal(failed.memoryRead, '8 chunks retrieved');
  assert.equal(failed.memoryWrite, 'Summary failed · 0 saved');
  const saved = info([{...recall, chunks: 0, recall_outcome: 'empty'}], {memories_saved: 2});
  assert.equal(saved.memoryRead, 'No matches');
  assert.equal(saved.memoryWrite, '2 notes accepted · indexing unverified');
  assert.equal(info([{...recall, chunks: 0, recall_outcome: 'warming_up'}], {}).memoryRead, 'Index warming up');
  assert.equal(info([{...recall, chunks: 0, recall_outcome: 'useful'}], {}).memoryRead, 'Recall succeeded · count unknown');
  assert.equal(info([], {memories_saved: 0}).memoryWrite, '0 saved');
  assert.equal(info([], {memory_errors: ['cognee.recall']}).memoryRead, 'Recall failed');
  assert.equal(info([{name:'memory.capture',status:'error',phase:'save'}],
    {memories_saved: 0, memory_errors:['memory.capture']}).memoryWrite, 'Save failed · result unconfirmed');
  assert.match(info([{name:'mcp__cognee__recall',status:'success'}], {}).memoryRead, /MCP recall calls succeeded × 1/);
  assert.equal(info([], {}).memoryRead, 'Not recorded');
  assert.equal(info([], {}).memoryWrite, 'Not recorded');
});

test('live memory distinguishes a request, a pending write and indexing of that exact document', async () => {
  const { memoryActivity } = await import('../memory/ui/sessionDiagnostics.ts');
  const data = {active:true, read:'requesting', write:'pending', notes:[]};
  assert.equal(memoryActivity(data, null).read, 'Requesting memory');
  const saving = {...data, read:'useful', chunks:1, write:'saving', notes:[{kind:'fix',text:'Keep retries bounded.'}]};
  assert.equal(memoryActivity(saving, null).write, 'Saving 1 note');
  assert.equal(memoryActivity(saving, null).read, '1 chunk retrieved');
  assert.match(memoryActivity({...saving, tool_read:'requesting'}, null).read, /MCP search in progress/);
  assert.match(memoryActivity({...saving, tool_read:'failed'}, null).read, /MCP search failed/);
  assert.match(memoryActivity({...saving, write:'save_unconfirmed', document:'id', indexed:true}, null).write, /unconfirmed/);
  const accepted = {...saving, write:'accepted', active:false};
  assert.match(memoryActivity(accepted, null).write, /accepted.*unverified/);
  assert.match(memoryActivity({...accepted, indexed:true}, null).write, /unverified/);
  assert.equal(memoryActivity({...accepted, document:'id', indexed:true}, null).write, '1 note saved and indexed');
  assert.match(memoryActivity({...accepted, document:'id', indexed:false}, null).write, /saved.*unconfirmed/);
  assert.match(memoryActivity({...saving, active:false}, null).write, /unconfirmed/);
  assert.equal(memoryActivity({...saving, active:false}, {memoryWrite:'Summary failed'}).write, 'Summary failed');
  assert.equal(memoryActivity(null, {memoryRead:'8 chunks retrieved',memoryWrite:'Summary failed'}).write, 'Summary failed');
});

test('loop and feedback labels distinguish stalled work, outages and missing history', async () => {
  const {loopLabel, feedbackLabel} = await import('../memory/ui/sessionDiagnostics.ts');
  assert.equal(loopLabel('inspection_loop', ['Loop detected after 15 rounds with repeated file inspections.']),
    'LOOP DETECTED · 15 rounds with repeated file inspections.');
  assert.equal(loopLabel('workflow_no_progress', ['model endpoint returned HTTP 502']), null);
  assert.equal(feedbackLabel({state:'completed', lessons:2, documents:1}), 'Completed · 2 lessons · 1 document');
  assert.equal(feedbackLabel(undefined), 'Not recorded');
  assert.equal(feedbackLabel({state:'completed', lessons:0}), 'Completed · 0 lessons');
  assert.equal(feedbackLabel({state:'failed', stage:'extract_agent_context'}), 'Failed · extract_agent_context');
});

test('memory inspector separates hits from whole records and model requests', async () => {
  const { memoryActivity } = await import('../memory/ui/sessionDiagnostics.ts');
  const data = { active:false, read:'empty', chunks:0, inspection:{
    attempts:2, with_memory:0, results:[{decision:'record_limit'}] } };
  assert.equal(memoryActivity(data, null).read, '1 found · 0 selected · context in 0/2 model requests');
});

test('memory health totals distinguish pending review, corrections and archives', async () => {
  const { healthTotals } = await import('../memory/ui/sessionDiagnostics.ts');
  assert.deepEqual(healthTotals([{counts:{disputed:2, active:8}}, {counts:{corrected:1, stale:1, archived:3}}]),
    {total:15, pending:3, corrected:1, archived:3});
});

test('diagnostic labels and memory states cover every recorded fallback', async () => {
  const {
    feedbackLabel, localWorkerRedirect, loopLabel, memoryActivity, traceCoverage,
  } = await import('../memory/ui/sessionDiagnostics.ts');
  const withStep = (step, end = {}) => sessionDiagnostics([
    { origin_function: 'popot.tools', method_return_value: { tool_batches: [[step]] } },
    { origin_function: 'popot.planner.completed', method_return_value: end },
  ]);
  assert.equal(withStep({ name: 'cognee.recall', status: 'error' }).memoryRead, 'Recall failed');
  assert.equal(withStep({ name: 'cognee.recall', status: 'pending' }).memoryRead, 'Not recorded');
  assert.equal(withStep({}, { project: 'popot' }).project, 'popot');

  const search = '?worker=ed19b0d3f77aa0e7&at=1797102609447';
  assert.equal(localWorkerRedirect('/local-login', { pathname: '/settings', search }), '/local-login');
  assert.match(traceCoverage({ planner: 1 }, {
    counts: { planner: 1, ghost: 2 }, agents: ['planner'],
  }), /^1 of 1 model requests · 2 extra LLM spans$/);

  assert.equal(loopLabel('inspection_loop', []), 'LOOP DETECTED');
  assert.equal(loopLabel('repeated_read_loop', []), 'LOOP DETECTED · Unchanged reads');
  assert.equal(loopLabel('output_read_loop', []), 'LOOP DETECTED · Output read errors');
  assert.equal(loopLabel('tool_loop_detected', []), 'LOOP DETECTED · Repeated tool calls');
  assert.equal(feedbackLabel({ state: 'completed', lessons: 1, documents: 2 }),
    'Completed · 1 lesson · 2 documents');
  assert.equal(feedbackLabel({ state: 'failed' }), 'Failed');
  assert.equal(feedbackLabel({ state: 'queued' }), 'Unconfirmed');

  assert.equal(withStep({ name: 'cognee.recall', status: 'success', recall_outcome: 'empty' }).memoryRead,
    'No matches');
  assert.deepEqual(memoryActivity(null, null), { read: 'Not recorded', write: 'Not recorded' });
  assert.deepEqual(memoryActivity(null, {}), { read: 'Not recorded', write: 'Not recorded' });
  assert.equal(memoryActivity({ active: false, read: 'failed', write: 'unknown' }, null).read, 'Recall failed');
  assert.equal(memoryActivity({ active: false, read: 'failed', write: 'unknown' }, null).write, 'Not recorded');
  assert.equal(memoryActivity({ active: false, read: 'pending', write: 'pending' }, null).read, 'Not requested');
  assert.equal(memoryActivity({ active: true, read: 'pending', write: 'summarizing' }, null).read,
    'Waiting for recall');
  assert.equal(memoryActivity({ active: true, read: 'pending', write: 'summarizing' }, null).write,
    'Preparing notes');
  assert.equal(memoryActivity({ active: false, read: 'pending', write: '' },
    { memoryRead: 'History read', memoryWrite: 'History write' }).read, 'History read');
  assert.equal(memoryActivity({ active: false, write: '' }, null).read, 'Not recorded');
  assert.equal(memoryActivity({ active: false, read: 'empty', chunks: 0, write: '' }, null).read, 'No matches');
  assert.equal(memoryActivity({ active: false, read: 'warming_up', write: '' }, null).read, 'Index warming up');
  assert.equal(memoryActivity({ active: false, read: 'useful', chunks: 3, write: '' }, null).read,
    '3 chunks retrieved');
  assert.equal(memoryActivity({ active: false, write: '', tool_read: 'returned' }, null).read,
    'Not recorded · Last MCP search returned');
  assert.equal(memoryActivity({ active: false, write: '', inspection: {
    attempts: 0, with_memory: 0, results: [{ decision: 'selected' }],
  } }, null).read, '1 found · 1 selected · no model requests recorded');
});

test('Task totals include blockers once, regardless of earlier attempts', () => {
  assert.equal(taskCounts(null), 'No linked AX tasks');
  assert.equal(taskCounts({turns: {}}), 'No linked AX tasks');
  assert.equal(taskCounts({tasks: [{status:'blocked'}]}), '1 AX task · 1 blocked');
  assert.equal(taskCounts({tasks: [{status:'completed', turns:[1, 2]}, {status:'blocked', turns:[3, 4, 5]}]}),
    '2 AX tasks · 1 completed · 1 blocked');
});
