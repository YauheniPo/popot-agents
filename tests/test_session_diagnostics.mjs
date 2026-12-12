import assert from 'node:assert/strict';
import test from 'node:test';
import { sessionDiagnostics } from '../memory/ui/sessionDiagnostics.ts';

test('AX turn outcome and memory health are independent, including historical turns', () => {
  const traces = [
    { origin_function: 'popot.backend_engineer.running', method_return_value: {outcome: 'running'} },
    { origin_function: 'popot.backend_engineer.failed', method_return_value: {
      outcome: 'partial', reason: 'work_budget_exhausted', memory_status: 'available', memory_errors: []
    } }
  ];
  assert.deepEqual(sessionDiagnostics(traces), {
    outcome: 'partial', reason: 'work_budget_exhausted', memory: 'available', errors: [], taskErrors: []
  });
  assert.equal(sessionDiagnostics(traces.slice(0, 1)), null);
  assert.equal(sessionDiagnostics([]), null);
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

test('transport errors have distinct labels including a legacy 502 with no known cause', async () => {
  const { providerFailureLabel } = await import('../memory/ui/sessionDiagnostics.ts');
  assert.equal(providerFailureLabel('dns_error'), 'DNS lookup failed');
  assert.equal(providerFailureLabel('connection_closed'), 'Connection closed');
  assert.equal(providerFailureLabel('upstream_http_502'), 'Provider HTTP 502 · Cause unknown');
  assert.equal(providerFailureLabel('unknown_http_502'), 'HTTP 502 · Cause unknown');
});
