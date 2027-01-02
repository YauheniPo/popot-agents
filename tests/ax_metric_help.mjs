import test from 'node:test';
import assert from 'node:assert/strict';
// Phoenix installs document listeners when the module first loads.
function browser() {
  const events = {}, heading = {}, lines = [{}, {}];
  const tip = {
    style:{}, offsetWidth:340, offsetHeight:140,
    setAttribute(key, value) { this[key] = value; },
    querySelector:() => heading, querySelectorAll:() => lines,
  };
  function addEventListener(type, handler) { events[type] = handler; }
  const doc = {
    body:{append(child) { this.child = child; }}, location:{pathname:'/datasets/d/experiments'},
    defaultView:{innerWidth:900, innerHeight:600, addEventListener},
    createElement:() => tip, addEventListener,
  };
  function element(tag, textContent, parentElement = doc.body) {
    const attrs = new Map();
    return {
      ownerDocument:doc, textContent, parentElement, childElementCount:0,
      getAttribute:key => attrs.get(key), setAttribute:(key, value) => attrs.set(key, value),
      removeAttribute:key => attrs.delete(key),
      matches(selector) {
        return selector === '[data-column-id]' ? attrs.has('data-column-id') : selector.split(',').includes(tag);
      },
      closest(selector) {
        return this.matches(selector) ? this : parentElement.closest?.(selector);
      },
      getBoundingClientRect:() => ({left:10, top:15, bottom:35, width:50, height:20, right:60}),
    };
  }
  return {doc, element, events, tip, heading, lines};
}

const phoenix = browser();
globalThis.document = phoenix.doc;
const {metricHelp, attachMetricHelp} = await import('../evals/metric-help.mjs')
  .finally(() => { delete globalThis.document; });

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

test('Phoenix follows replaced table headers and leaves room for the native score popover', () => {
  const {doc, element, events, tip, heading, lines} = phoenix;
  assert.equal(doc.body.child, tip);
  assert.equal(tip.role, 'tooltip');
  const header = element('th', 'Score');
  header.setAttribute('data-column-id', 'annotation-popot.eval.total_tokens');
  const table = element('table', '');
  table.tHead = {rows:[{cells:[null, header]}]};
  const cell = element('td', '120', table);
  cell.cellIndex = 1;
  events.pointerover({target:element('span', '120', cell)});
  assert.equal(heading.textContent, 'popot.eval.total_tokens');
  assert.match(lines[0].textContent, /Среднее по повторам/);
  assert.match(lines[1].textContent, /Mean over repetitions/);
  assert.equal(tip.style.left, '74px');
  assert.equal(tip.style.top, '10px');
  cell.getBoundingClientRect = () => ({left:400, top:320, bottom:340, width:50, height:20, right:450});
  events.pointerover({target:cell});
  assert.equal(tip.style.left, '74px');
  events.pointerout();
  events.focusin({target:cell});
  assert.equal(tip.style.left, '46px');
  assert.equal(tip.style.top, '260px');
  events.focusout();
  doc.defaultView.innerWidth = 500;
  cell.getBoundingClientRect = () => ({left:320, top:320, bottom:340, width:50, height:20, right:370});
  table.tHead.rows[0].cells[1] = element('th', 'avg latency');
  events.pointerover({target:cell});
  assert.equal(tip.style.top, '172px');
  assert.equal(tip.style.left, '150px');
  assert.deepEqual(lines.map(line => line.textContent), metricHelp('avg latency'));
  events.pointerdown();
  assert.equal(tip.hidden, true);
  for (const head of [null, {rows:[]}, {rows:[{cells:[null, element('th', 'Unknown')]}]}]) {
    table.tHead = head;
    events.pointerover({target:cell});
    assert.equal(tip.hidden, true);
  }
});

test('Phoenix scopes help to metric labels and annotations across navigation', () => {
  const {doc, element, events, tip, heading, lines} = phoenix;
  doc.location.pathname = '/datasets/d/experiments';
  const column = element('div', 'workflow.tool_errors');
  column.setAttribute('data-column-id', 'errors');
  events.pointerover({target:column});
  assert.deepEqual(lines.map(line => line.textContent), metricHelp('workflow.tool_errors'));
  const label = element('label', 'success');
  events.focusin({target:element('span', '', label)});
  assert.equal(heading.textContent, 'success');
  events.keydown({key:'Enter'});
  assert.equal(tip.hidden, false);
  events.keydown({key:'Escape'});
  assert.equal(tip.hidden, true);
  for (const target of [element('span', 'success'), element('code', 'workflow.tool_errors'),
    element('span', 'x'.repeat(151), label), {...element('div', 'workflow.tool_errors'), childElementCount:7}]) {
    events.pointerover({target});
    assert.equal(tip.hidden, true);
  }
  doc.location.pathname = '/projects/p/traces';
  events.focusin({target:label});
  assert.equal(tip.hidden, true);
  const chip = element('span', 'popot.judge.recovery');
  events.pointerover({target:chip});
  assert.equal(tip.hidden, false);
  assert.deepEqual(lines.map(line => line.textContent), metricHelp(chip.textContent));
  doc.location.pathname = '/settings';
  events.pointerover({target:chip});
  assert.equal(tip.hidden, true);
});

test('Dialog help stays inside the modal and clears its own accessibility link on close', () => {
  const {doc, element, events, tip} = browser();
  const dialog = {ownerDocument:doc, append:doc.body.append, addEventListener:doc.addEventListener};
  const anchor = element('button', 'success');
  const hide = attachMetricHelp(dialog, target => ({anchor:target, name:'success', text:metricHelp('success')}));
  events.click({target:anchor});
  assert.equal(dialog.child, tip);
  assert.equal(tip.style.top, '43px');
  assert.equal(anchor.getAttribute('aria-describedby'), tip.id);
  events.close();
  assert.equal(tip.hidden, true);
  assert.equal(anchor.getAttribute('aria-describedby'), undefined);
  events.focusin({target:anchor});
  anchor.setAttribute('aria-describedby', 'other');
  hide();
  assert.equal(anchor.getAttribute('aria-describedby'), 'other');
});
