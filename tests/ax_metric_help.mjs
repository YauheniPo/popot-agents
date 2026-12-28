import test from 'node:test';
import assert from 'node:assert/strict';
import {metricHelp} from '../evals/metric-help.mjs';

test('Phoenix metric help distinguishes calls, shell exits and judge decisions in both languages', () => {
  for (const name of ['popot.eval.tool_calls.bash', 'popot.eval.shell_commands', 'popot.eval.failed_commands',
    'popot.eval.ungraded_errors', 'popot.eval.recovered_errors', 'popot.eval.unrecovered_errors',
    'popot.eval.total_tokens', 'workflow.tool_errors', 'popot.judge.recovery', 'popot-workflow-v1.recovery',
    'popot-objective-v1.observed_failure', 'success', 'avg latency']) {
    const [ru, en] = metricHelp(name);
    assert.match(ru, /[а-я]/i, name);
    assert.match(en, /[a-z]/i, name);
    assert.notEqual(ru, en);
  }
  assert.match(metricHelp('popot.eval.tool_calls.read_file')[1], /read_file/);
  assert.match(metricHelp('popot.eval.failed_commands')[1], /non-zero/);
  assert.notDeepEqual(metricHelp('popot.judge.false_completion'), metricHelp('false_completion'));
  assert.equal(metricHelp('constructor'), undefined);
  assert.equal(metricHelp('my experiment'), undefined);
});
