import assert from 'node:assert/strict';
import test from 'node:test';
import { registerUiHooks } from './helpers/ui_harness.mjs';
import { mount, text } from './helpers/ui_react_stub.mjs';

registerUiHooks();
const {default: TaskList} = await import('../memory/ui/TaskList.tsx');

test('Task list keeps a completed task together across retries and opens the exact attempt', () => {
  const selected = [];
  const props = {children:'Latest attempts', select:id => selected.push(id), selected:'older',
    summary:{tasks:[{id:'one', status:'completed', turns:[
      {id:'latest', at:140, role:'planner'}, {id:'older', at:120, role:'qa_engineer'},
      {id:'expired', at:110}]}], unlinked:1,
      turns:{latest:{status:'completed'}, older:{status:'recovered', issues:['model','tools']}}}};
  const view = mount(TaskList, props);
  assert.equal(view.findAll('details').length, 1);
  assert.equal(view.find('details').props.open, true);
  assert.match(text(view.find('summary')), /3 turns$/);
  assert.match(text(view.tree), /No turn data/);
  const older = view.findAll('button').find(b => b.props.title === 'older');
  assert.match(text(older), /model · tools/);
  older.props.onClick();
  assert.deepEqual(selected, ['older']);
  view.findAll('button').find(b => text(b) === 'Recent turns').props.onClick();
  view.render();
  assert.match(text(view.tree), /Latest attempts/);
  view.findAll('button').find(b => text(b) === 'Tasks (1)').props.onClick();
  const task = props.summary.tasks[0];
  view.render({...props, summary:{...props.summary, tasks:[{...task, turns:[task.turns[0]]}]}});
  assert.match(text(view.find('summary')), /1 turn$/);
  view.render({...props, summary:null});
  assert.equal(view.tree, props.children);
});
