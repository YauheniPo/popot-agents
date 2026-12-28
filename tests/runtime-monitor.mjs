import test from 'node:test';
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {render, value, projectFromPage, projectFilters, installRuntimeHelp} from '../evals/runtime-monitor.mjs';

const fixture = JSON.parse(execFileSync('python3', ['-c', `
import sys
sys.path.insert(0,'tests')
from test_runtime_monitor import NOW, database, collect, report, span, json
db=database()
span(db, 2, duration=700, popot={'role':'<b>Planner</b>'})
span(db, 2, 'LLM', parent='root', llm={'model_name':'<img>', 'token_count':{'total':500}})
db.execute("INSERT INTO span_annotations VALUES (1,'popot.task_completion',.5,'<script>','{\\"monitor_sample\\":\\"anomaly\\"}')")
print(json.dumps(dict(pending=0, **report(collect(db,NOW,{}),NOW))))
`]));

test('monitor renders all tabs with escaped trace content, metric help and native links', () => {
  for (const tab of ['Overview','Performance','Anomalies','Quality']) {
    const html = render(fixture, tab, 86400);
    assert.doesNotMatch(html, /<script>|<img>|<b>Planner|undefined|NaN|Infinity/);
    if (tab==='Anomalies') {
      assert.match(html, /&lt;script&gt;/);
      assert.ok(html.includes('/projects/UHJvamVjdDox/traces/' + fixture.anomalies[0].id));
    } else {
      assert.match(html, /<svg/);
      assert.match(html, /tabindex="0" class="metric" data-metric="/);
    }
  }
});

test('missing values and zero cost have distinct representations', () => {
  assert.equal(value('cost', null), '—');
  assert.equal(value('cost', 0), '$0');
  assert.equal(value('failure_rate', .2), '20%');
  assert.match(render({count:0},'Overview',3600),/No completed tasks/);
  assert.match(render({state:'error'},'Overview',3600),/unavailable/);
});

test('uses the open Phoenix project and lets a shared link override it', () => {
  const catalog={id:130,projects:[{id:4},{id:122},{id:130}]};
  assert.equal(projectFromPage(catalog,'/projects',''),130);
  assert.equal(projectFromPage(catalog,'/projects/UHJvamVjdDo0/traces',''),4);
  assert.equal(projectFromPage(catalog,'/dashboards/projects/UHJvamVjdDoxMjI%3D',''),122);
  assert.equal(projectFromPage(catalog,'/projects/UHJvamVjdDo0','#runtime-monitor/122'),122);
  assert.equal(projectFromPage(catalog,'/projects','#runtime-monitor/999'),999);
  assert.deepEqual(projectFilters(122,130),{project:'122',origin:'all',role:'',model:'',tool:''});
  assert.equal(projectFilters(130,130).origin,'direct');
});

test('read-only project uses its own trace links and saved scores', () => {
  const other={...fixture,project:122,runtime:false,samples:{saved:fixture.samples.anomaly}};
  assert.match(render(other,'Anomalies',86400),/\/projects\/UHJvamVjdDoxMjI=\/traces\//);
  assert.match(render(other,'Quality',86400),/Saved · mean scores/);
  assert.doesNotMatch(render(other,'Overview',86400),/queued across origins/);
});

test('numeric cells and summary cards expose metric help without a native title delay', () => {
  const overview=render(fixture,'Overview',86400);
  const card=overview.match(/<article[^>]*>[^]*?Completed runs[^]*?<\/article>/)[0];
  assert.ok(card.includes('data-metric="runs"'), 'No metric help on the Completed runs value');
  const performance=render(fixture,'Performance',86400);
  const row=performance.split('<tr>').find(s=>s.includes('Task duration') && s.includes('<td'));
  assert.match(row, /<td data-metric="duration" data-stat="p95">/);
  assert.match(performance, /data-metric="p95"/);
  assert.doesNotMatch(performance, /class="metric" title=/);
});

test('hover and focus show RU and EN help inside the modal, including after a redraw', () => {
  const handlers={}, attrs={}, heading={}, lines=[{},{}];
  const tip={
    style:{}, offsetWidth:340, offsetHeight:140,
    setAttribute(name,val){this[name]=val;},
    querySelector:()=>heading, querySelectorAll:()=>lines,
  };
  const dialog={
    ownerDocument:{createElement:()=>tip,defaultView:{innerWidth:800,innerHeight:500,addEventListener(){}}},
    append(node){this.child=node;},
    addEventListener(type,handler){handlers[type]=handler;},
  };
  const hide=installRuntimeHelp(dialog);
  assert.equal(dialog.child,tip);
  assert.equal(tip.role,'tooltip');
  assert.equal(tip.hidden,true);
  for (const tab of ['Overview','Performance','Anomalies','Quality']) {
    const html=render(fixture,tab,86400);
    const triggers=html.matchAll(/data-metric="([^"]+)"(?: data-stat="([^"]+)")?/g);
    let count=0;
    for (const [,metric,stat] of triggers) {
      const anchor={
        dataset:{metric,stat},
        getBoundingClientRect:()=>({left:740,right:796,top:50,bottom:75,width:56,height:25}),
        getAttribute:name=>attrs[name], setAttribute:(name,val)=>{attrs[name]=val;},
        removeAttribute:name=>{delete attrs[name];},
      };
      const target={closest:selector=>selector==='[data-metric]'?anchor:null};
      handlers.pointerover({target});
      assert.equal(tip.hidden,false,metric);
      assert.equal(attrs['aria-describedby'],tip.id);
      assert.match(lines[0].textContent,/[а-я]/i,metric);
      assert.match(lines[1].textContent,/[a-z]/i,metric);
      assert.equal(tip.style.left,'450px');
      if (stat==='p95') assert.match(lines[1].textContent,/95%/);
      handlers.pointerout();
      assert.equal(tip.hidden,true);
      assert.equal(attrs['aria-describedby'],undefined);
      handlers.focusin({target});
      assert.equal(tip.hidden,false);
      hide();
      assert.equal(tip.hidden,true);
      count++;
    }
    assert.ok(count>0,tab);
  }
});
