import test from 'node:test';
import assert from 'node:assert/strict';
import {datasetId, selection} from '../evals/run-ax.mjs';

test('Run AX follows native dataset pages and excludes experiment comparisons', () => {
  assert.equal(datasetId('/datasets/RGF0YXNldDoxNA%3D%3D/experiments'), 'RGF0YXNldDoxNA==');
  assert.equal(datasetId('/datasets/RGF0YXNldDoxNA=='), 'RGF0YXNldDoxNA==');
  for (const path of ['/datasets', '/datasets/d/compare', '/projects/d', '/datasets/%cr', '/datasets/not%20an%20id']) {
    assert.equal(datasetId(path), null);
  }
});

test('Trial count and external consent follow both model selections', () => {
  assert.deepEqual(selection('ollama-local/a', 'ollama-local/b', 2, 5), {trials:10, external:false});
  assert.equal(selection('remote/a', 'ollama-local/b', 1, 1).external, true);
  assert.equal(selection('ollama-local/a', 'remote/b', 1, 1).external, true);
});

test('Run AX explains the trial total and how to fix an invalid selection', async () => {
  const {trialSummary} = await import('../evals/run-ax.mjs');
  assert.equal(trialSummary(0, 1, 100), 'Select at least one task');
  assert.equal(trialSummary(1, 1, 100), '1 task × 1 repetition = 1 trial');
  assert.equal(trialSummary(6, 2, 100), '6 tasks × 2 repetitions = 12 trials');
  assert.equal(trialSummary(6, 17, 100), '102 trials exceed the limit of 100');
  assert.equal(trialSummary(2, 1.5, 100), 'Enter a whole number of repetitions from 1 to 50');
  assert.equal(trialSummary(101, 1, 100), 'Select at most 100 tasks');
});

test('Run AX uses dataset choices only, including renamed bindings and output overrides', async () => {
  const {bindingOptions} = await import('../evals/run-ax.mjs');
  const definitions = [
    {id:'w', type:'llm', name:'global', output_configs:[{name:'task_completion'}]},
    {id:'orphan', type:'llm', name:'not-attached', output_configs:[{name:'task_completion'}]},
    {id:'c', type:'code', name:'code', language:'PYTHON', sandbox_config_id:'monty', output_configs:
      ['success','functional_success','false_completion'].map(name=>({name}))}
  ];
  const bound = [{id:'b1', name:'custom-judge', evaluator_id:'w', evaluator_type:'llm'},
    {id:'b2', name:'strict', evaluator_id:'c', evaluator_type:'code'},
    {id:'b3', name:'other', evaluator_id:'w', evaluator_type:'llm', output_configs:[{name:'irrelevant'}]}];
  const options = bindingOptions(bound,definitions,['monty']);
  assert.deepEqual(options.llm.map(b=>b.name),['custom-judge']);
  assert.deepEqual(options.code.map(b=>b.name),['strict']);
  assert.equal(bindingOptions(bound,definitions,[]).code.length,0);
});
