import test from 'node:test';
import assert from 'node:assert/strict';

// Only the controls used by the launch dialog. Keep the markup and handlers in run-ax.
class Element {
  children = [];
  dataset = {};
  attributes = new Map();
  selectors = new Map();
  checked = false;

  attachShadow() { return root; }
  append(node) { this.children.push(node); }
  replaceChildren() { this.children = []; this.textContent = ''; }
  querySelector(selector) {
    if (!this.selectors.has(selector)) {
      const field = new Element();
      field.hidden = this.innerHTML?.includes('<' + selector + ' hidden');
      this.selectors.set(selector, field);
    }
    return this.selectors.get(selector);
  }
  querySelectorAll(selector) {
    assert.equal(selector, 'input:enabled');
    return this.children.map(task => task.querySelector('input')).filter(input => !input.disabled);
  }
  setAttribute(name, value) { this.attributes.set(name, value); }
  toggleAttribute(name, enabled) {
    if (enabled) this.attributes.set(name, '');
    else this.attributes.delete(name);
  }
  scrollIntoView(options) { this.scroll = options; }
  stepDown() { this.value--; }
  stepUp() { this.value++; }
  get valueAsNumber() { return Number(this.value); }
  get validity() {
    return {valid: Number.isInteger(this.valueAsNumber) && this.value >= 1 && this.value <= this.max};
  }
}

class Select extends Element {
  selectedIndex = -1;
  get options() { return this.children; }
  get value() { return this.selectedOptions[0]?.value ?? ''; }
  get selectedOptions() { return [this.options[this.selectedIndex]]; }
  append(option) {
    super.append(option);
    if (option.selected || this.selectedIndex < 0) this.selectedIndex = this.options.length - 1;
  }
  replaceChildren() {
    super.replaceChildren();
    this.selectedIndex = -1;
  }
}

const root = new Element();
const fields = {};
root.getElementById = id => fields[id];
Object.defineProperty(root, 'innerHTML', {set(html) {
  for (const [,tag,id] of html.matchAll(/<(\w+)[^>]*\sid="([\w-]+)"/g)) {
    fields[id] = Object.assign(tag === 'select' ? new Select() : new Element(), {id});
  }
}});

const doc = {
  body: new Element(), documentElement: {dataset:{}}, location: {pathname:'/datasets'},
  defaultView: {getComputedStyle: () => ({colorScheme:'light'})},
  createElement: () => new Element(),
};
const dialog = root.querySelector('dialog');
dialog.close = () => { dialog.open = false; };
dialog.showModal = () => { dialog.open = true; };
const form = root.querySelector('form');
form.reset = () => { fields.repeat.value = 1; fields.external.checked = false; };
form.checkValidity = () => fields.repeat.validity.valid && !!fields.objective.value &&
  !!fields.evaluator.value && (!fields.external.required || fields.external.checked);
const input = (target, properties) => form.oninput({target:Object.assign(target, properties)});
const submit = () => form.onsubmit({preventDefault() {}});

let sync;
test.before(async t => {
  t.mock.method(globalThis, 'setInterval', fn => { sync = fn; });
  globalThis.document = doc;
  try {
    await import('../evals/run-ax.mjs');
  } finally {
    delete globalThis.document;
  }
});

const endpoint = '/_popot/ax';
const dataset = 'ZA==';
const path = '/datasets/ZA%3D%3D';
const settings = endpoint + '/ZA%3D%3D';
const bindings = '/v1' + path + '/evaluators';
const objective = {id:'code/binding', name:'popot-objective-v1', evaluator_id:'c', evaluator_type:'code'};
const judge = {id:'judge', name:'quality', evaluator_id:'w', evaluator_type:'llm'};
const example = {id:'e1', name:'first_task', task:'Check work', role:'qa_engineer', valid:true};

async function launcher(t) {
  const routes = {
    [endpoint]: {state:'idle'},
    [settings]: {examples:[example], roles:['qa_engineer'], max_trials:4, evaluator:judge.name, version:'v2',
      variants:[{name:'cloud',model:'remote/x',parameters:{reasoning_effort:'high'}},
        {name:'qwen4-local',model:'ollama-local/qwen',parameters:{}}],
      judges:['ollama-local/judge','remote/judge']},
    ['/v1' + path]: {data:{name:'Regression'}},
    [bindings]: {data:[objective,judge]},
    '/v1/sandbox_configs': {data:[{id:'safe', backend_type:'MONTY', is_usable:true}]},
    '/v1/evaluators/c': {data:{id:'c',type:'code',language:'PYTHON',sandbox_config_id:'safe',
      output_configs:['success','functional_success','false_completion'].map(name => ({name}))}},
    '/v1/evaluators/w': {data:{id:'w',type:'llm',output_configs:[{name:'task_completion'}]}},
  };
  const writes = [];
  t.mock.method(globalThis, 'fetch', async (url, opts) => {
    const key = opts.method === 'POST' ? 'POST ' + url : url;
    if (opts.body) {
      const data = JSON.parse(opts.body);
      writes.push({url, data});
      if (url === bindings) {
        const binding = [objective,judge].find(b => b.evaluator_id === data.evaluator_id);
        routes[bindings].data.push(binding);
        return Response.json({data:binding});
      }
    }
    const result = await routes[key];
    assert.ok(result, 'Unexpected request ' + key);
    return result instanceof Response ? result : Response.json(result);
  });
  const timers = new Map();
  t.mock.method(globalThis, 'setTimeout', (callback, ms) => {
    timers.set(ms, callback);
    return ms;
  });
  t.mock.method(globalThis, 'clearTimeout', id => timers.delete(id));
  async function navigate(pathname) {
    doc.location.pathname = pathname;
    return sync();
  }
  await navigate('/datasets');
  await navigate(path + '/examples');
  return {routes, writes, timers, navigate};
}

async function openTasks(t) {
  const ui = await launcher(t);
  const {routes} = ui;
  routes[settings].examples.push({...example, id:'e2', name:null}, {...example, id:'invalid', valid:false});
  routes[bindings].next_cursor = 'next+';
  routes[bindings + '?cursor=next%2B'] = {data:[{...judge, id:'alt', name:'Alternative'}]};
  await fields.open.onclick();
  assert.equal(fields.error.textContent, '');
  return ui;
}

test('Run AX shows paginated bindings and expands task instructions without selecting them', async t => {
  await openTasks(t);
  assert.equal(fields.dataset.textContent, 'Regression');
  assert.equal(fields.count.textContent, '0 of 2');
  assert.equal(fields['variant-value'].textContent, 'ollama-local/qwen');
  assert.equal(fields['objective-link'].href, path + '/evaluators/code%2Fbinding');
  assert.equal(fields['objective-link'].querySelector('span').textContent, objective.name);
  assert.equal(fields['evaluator-link'].querySelector('span').textContent, 'Edit');
  const [first, second, invalid] = fields.tasks.children;
  assert.equal(first.querySelector('strong').textContent, 'First task');
  assert.equal(first.querySelector('.role').textContent, 'QA engineer');
  assert.equal(second.querySelector('strong').textContent, 'Task 2');
  assert.equal(invalid.querySelector('button').hidden, true);
  const details = first.querySelector('p');
  assert.equal(details.hidden, true);
  const expand = first.querySelector('button');
  expand.onclick();
  assert.equal(details.hidden, false);
  assert.equal(details.textContent, example.task);
  assert.deepEqual(first.scroll, {block:'nearest'});
  expand.onclick();
  assert.equal(expand.attributes.get('aria-expanded'), 'false');
  assert.equal(first.querySelector('input').checked, false);

  input(first.querySelector('input'), {checked:true});
  assert.equal(fields.toggle.indeterminate, true);
});

test('Run AX launches the chosen tasks once with the approved providers and follows results', async t => {
  const {routes, writes, timers} = await openTasks(t);
  input(fields.toggle, {checked:true});
  fields.more.onclick();
  assert.equal(fields.summary.textContent, '2 tasks × 2 repetitions = 4 trials');
  assert.equal(fields.more.disabled, true);
  input(fields.repeat, {value:3});
  assert.equal(fields.submit.disabled, true);
  assert.ok(fields.summary.attributes.has('data-invalid'));
  fields.less.onclick();
  input(fields.variant, {selectedIndex:0});
  assert.equal(fields['variant-value'].textContent, 'remote/x · high');
  assert.equal(fields.consent.hidden, false);
  input(fields.external, {checked:true});
  input(fields.judge, {selectedIndex:1});
  assert.equal(fields.external.checked, false);
  assert.equal(fields.submit.disabled, true);
  input(fields.external, {checked:true});
  assert.equal(fields.submit.disabled, false);

  routes['POST ' + endpoint] = {state:'queued', id:'job', variant:'cloud', trials:4};
  const pending = submit();
  assert.equal(fields.submit.textContent, 'Starting…');
  await submit();
  await pending;
  assert.deepEqual(writes, [{url:endpoint, data:{dataset, version:'v2', variant:'cloud', judge:'remote/judge',
    examples:['e1','e2'], repetitions:2, evaluator:'quality', objective:objective.name, external:true}}]);
  assert.match(fields.status.textContent, /queued.*4 trials/);
  assert.equal(fields.submit.disabled, true);
  routes[endpoint] = {state:'completed', id:'job', dataset, experiment:'exp/1'};
  await timers.get(3500)();
  assert.match(fields.status.textContent, /Experiment finished/);
  assert.equal(fields.results.href, path + '/compare?experimentId=exp%2F1');
  fields.cancel.onclick();
  assert.equal(dialog.open, false);
});

test('Run AX attaches missing definitions using separate judge and objective mappings', async t => {
  const {routes, writes} = await launcher(t);
  routes[bindings].data = [{evaluator_type:'custom'}];
  await fields.open.onclick();
  assert.equal(fields.count.textContent, '1 of 1');
  assert.match(fields.runtime.textContent, /Attach the missing/);
  assert.equal(fields.submit.disabled, true);
  assert.equal(fields['evaluator-link'].hidden, true);
  routes['/v1/evaluators?type=llm&name=quality'] = {data:[]};
  await fields.setup.onclick();
  assert.match(fields.error.textContent, /Missing Phoenix definition quality/);
  assert.equal(fields.setup.disabled, false);

  routes['/v1/evaluators?type=llm&name=quality'] = {data:[{id:'w'}]};
  routes['/v1/evaluators?type=code&name=popot-objective-v1'] = {data:[{id:'c'}]};
  await fields.setup.onclick();
  assert.deepEqual(writes, [
    {url:bindings, data:{name:'quality', evaluator_id:'w', input_mapping:{
      literal_mapping:{}, path_mapping:{evidence:'$.output.evidence'}}}},
    {url:bindings, data:{name:objective.name, evaluator_id:'c', input_mapping:{
      literal_mapping:{}, path_mapping:{facts:'$.output.facts'}}}},
  ]);
  assert.equal(fields.setup.hidden, true);
  assert.equal(fields.submit.disabled, false);
  assert.equal(fields.error.textContent, '');
});

test('Run AX leaves existing bindings alone and ignores setup results after closing', async t => {
  const {routes, writes} = await launcher(t);
  routes[bindings].data = [judge];
  await fields.open.onclick();
  routes['/v1/evaluators?type=code&name=popot-objective-v1'] = {data:[{id:'c'}]};
  const pending = fields.setup.onclick();
  fields.close.onclick();
  await pending;
  assert.equal(writes.length, 1);
  assert.equal(writes[0].data.evaluator_id, 'c');
  assert.equal(fields.objective.value, '');
});

test('Run AX reports a failed launch without resending the experiment', async t => {
  const {routes, writes} = await launcher(t);
  await fields.open.onclick();
  routes['POST ' + endpoint] = new Response(null, {status:401});
  routes[endpoint] = {state:'failed', dataset, phase:'import', id:'abc'};
  await submit();
  assert.equal(writes.length, 1);
  assert.match(fields.error.textContent, /Reload Phoenix/);
  assert.match(fields.status.textContent, /failed during import.*ax-abc/);
  assert.equal(fields.results.hidden, true);
  assert.equal(fields.submit.disabled, false);
});

test('Run AX blocks an offline launcher and surfaces status and configuration failures', async t => {
  const {routes,timers} = await launcher(t);
  routes[endpoint] = {online:false};
  await fields.open.onclick();
  assert.match(fields.status.textContent, /launcher offline/);
  assert.equal(fields.submit.disabled, true);
  routes[endpoint] = Response.json({detail:'Queue unavailable'}, {status:503});
  await timers.get(3500)();
  assert.equal(fields.error.textContent, 'Queue unavailable');
  assert.equal(fields.submit.disabled, true);
  fields.close.onclick();
  routes[endpoint] = {state:'idle'};
  routes[settings] = new Response('unavailable', {status:502});
  await fields.open.onclick();
  assert.equal(fields.error.textContent, 'Phoenix request failed (HTTP 502).');
  assert.equal(fields.loading.hidden, true);
  assert.equal(fields.columns.hidden, true);
});

test('Run AX waits for session renewal and hides the launcher from unauthorized users', async t => {
  const {navigate, routes, timers} = await launcher(t);
  routes[endpoint] = new Response(null, {status:401});
  const renewal = navigate('/datasets/other');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(fields.open.hidden, true);
  routes[endpoint] = {state:'idle'};
  timers.get(1500)();
  await renewal;
  assert.equal(fields.open.hidden, false);
  routes[endpoint] = new Response(null, {status:403});
  await navigate('/datasets/restricted');
  assert.equal(fields.open.hidden, true);
  routes[endpoint] = new Response(null, {status:500});
  await navigate('/datasets/retry');
  assert.equal(fields.open.hidden, false);
  assert.match(fields.open.title, /HTTP 500/);
});

test('Run AX ignores late replies when the dataset changes or the dialog closes', async t => {
  const {navigate} = await launcher(t);
  const opening = fields.open.onclick();
  fields.close.onclick();
  await opening;
  assert.equal(fields.columns.hidden, true);
  await navigate('/datasets');
  const stale = navigate('/datasets/old');
  await navigate('/projects');
  await stale;
  assert.equal(fields.open.hidden, true);
  await navigate('/projects');
  assert.equal(dialog.open, false);
});
