import test from 'node:test';
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {setImmediate} from 'node:timers/promises';

const ui=monitorPage();
globalThis.document=ui.doc;
const {render, value, projectFromPage, projectFilters, installRuntimeHelp} =
  await import('../evals/runtime-monitor.mjs').finally(()=>{delete globalThis.document;});

const trace = {role:'<b>Planner</b>', model:'<Img alt="model">', explanation:"<ScRiPt type='text/plain'>&"};
const [fixture, clean] = JSON.parse(execFileSync('python3', ['-c', `
import sys
sys.path.insert(0,'tests')
from test_runtime_monitor import NOW, database, collect, report, span, json
db=database()
trace=json.loads(sys.argv[1])
for i in range(40):
    history=i>=20
    end=NOW-(90000 if history else 900)
    root=span(db, i+1, duration=100 if history else 700, end=end, popot={'role':trace['role']})
    span(db, i+1, 'LLM', parent='root', end=end, duration=35,
         llm={'model_name':trace['model'], 'token_count':{'total':1000 if history else 500}})
    if i in (0,20):
        db.execute("INSERT INTO span_annotations VALUES (?,'popot.task_completion',?,?,?)",
                   (root, .25 if history else .5, trace['explanation'], json.dumps({'monitor_sample':'anomaly'})))
monitored=dict(pending=0, **report(collect(db,NOW,{}),NOW))
span(db,41,popot={'role':'new'})
clean=dict(pending=0, **report(collect(db,NOW,{}),NOW,role='new',window=3600))
print(json.dumps([monitored,clean]))
`, JSON.stringify(trace)]));

test('monitor renders all tabs with escaped trace content, metric help and native links', () => {
  for (const tab of ['Overview','Performance','Anomalies','Quality']) {
    const html = render(fixture, tab, 86400);
    for (const raw of Object.values(trace)) assert.ok(!html.includes(raw), tab);
    assert.doesNotMatch(html, /undefined|NaN|Infinity/);
    assert.ok(html.includes('&lt;Img alt=&quot;model&quot;&gt;'), tab);
    if (tab!=='Performance') assert.ok(html.includes('&lt;b&gt;Planner&lt;/b&gt;'), tab);
    if (tab==='Anomalies') {
      assert.ok(html.includes('&lt;ScRiPt type=&#39;text/plain&#39;&gt;&amp;'));
      assert.ok(html.includes('LLM · &lt;Img alt=&quot;model&quot;&gt;'));
      assert.ok(html.includes('<div class="wrap">—</div>'));
      assert.ok(html.includes('/projects/UHJvamVjdDox/traces/' + fixture.anomalies[0].id));
    } else {
      assert.match(html, /<svg/);
      assert.match(html, /tabindex="0" class="metric" data-metric="/);
    }
  }
});

test('baseline comparisons distinguish relative change from score percentage points', () => {
  const performance=render(fixture,'Performance',86400,'tokens');
  assert.ok(performance.includes('<span class="ok">-50%</span>'));
  assert.ok(performance.includes('<span class="warn">+600%</span>'));
  assert.ok(performance.includes('<span class="">0 pp</span>'));
  assert.ok(performance.includes('stroke-dasharray="4 5"'));
  assert.ok(render(fixture,'Quality',86400).includes('<span class="ok">+25 pp</span>'));
  assert.match(render(fixture,'Overview',86400),/CRITICAL.*Task duration/);
});

test('no prior tasks, flags or grades show distinct empty states', () => {
  const overview=render(clean,'Overview',3600);
  assert.match(overview,/Building a baseline/);
  assert.doesNotMatch(overview,/stroke-dasharray/);
  assert.match(render(clean,'Anomalies',3600),/No flagged tasks/);
  assert.match(render(clean,'Quality',3600),/No completed reviews/);
});

test('missing values and zero cost have distinct representations', () => {
  assert.equal(value('cost', null), '—');
  assert.equal(value('cost', 0), '$0');
  assert.equal(value('failure_rate', .2), '20%');
  assert.equal(value('judge_duration', .025), '25 ms');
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
  assert.equal(projectFromPage({projects:catalog.projects},'/projects/unknown',''),4);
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
    const triggers=html.matchAll(/data-metric="([^"]+)"(?: data-stat="([^"]+)"| data-point="([^"]+)")?/g);
    let count=0;
    for (const [,metric,stat,point] of triggers) {
      const anchor={
        dataset:{metric,stat,point},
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
      if (point) assert.ok(heading.textContent.endsWith(point));
      if (stat==='p95') assert.match(lines[1].textContent,/95%/);
      handlers.pointerout();
      assert.equal(tip.hidden,true);
      assert.equal(attrs['aria-describedby'],undefined);
      handlers.focusin({target});
      assert.equal(tip.hidden,false);
      hide();
      assert.equal(tip.hidden,true);
      handlers.pointerover({target});
      handlers.pointerover({target:{closest:()=>null}});
      assert.equal(tip.hidden,true);
      count++;
    }
    assert.ok(count>0,tab);
  }
});

function monitorPage() {
  const location=new URL('https://phoenix.test/');
  const history={replaceState(_state,_title,url){location.href=new URL(url,location).href;}};
  const view=Object.assign(new EventTarget(),{
    location,history,setInterval(callback,interval){this.tick=callback;this.interval=interval;},
  });
  const dialog=Object.assign(new EventTarget(),{
    open:false, append(node){this.tooltip=node;},
    showModal(){this.open=true;}, close(){this.open=false;this.onclose();},
  });
  const buttons=['Overview','Performance','Anomalies','Quality'].map(textContent=>({
    textContent,setAttribute(name,value){this[name]=value;},
  }));
  const filters={contains:node=>Boolean(node?.name)};
  const content={set textContent(text){this.innerHTML=text;}};
  const elements={dialog,section:content,'.filters':filters,nav:{},main:{},'#entry':{},'#close':{},'#state':{},'#warning':{}};
  const shadow={querySelector:s=>elements[s],querySelectorAll:s=>s==='nav button'?buttons:[]};
  const doc=Object.assign(new EventTarget(),{
    defaultView:view,body:{append(host){this.host=host;}},
    createElement:()=>({style:{},attachShadow:()=>shadow,setAttribute(name,value){this[name]=value;}}),
  });
  dialog.ownerDocument=doc;
  return {
    doc,view,location,dialog,buttons,filters,content,
    entry:elements['#entry'],close:elements['#close'],state:elements['#state'],warning:elements['#warning'],
    tab(target){elements.nav.onclick({target});},
    change(target){
      shadow.activeElement=target;
      elements.main.onchange({target});
    },
    blur(){shadow.activeElement=null;},
  };
}

test('Phoenix retries the catalog, opens the monitor and switches tabs without refetching', async t=>{
  const projectPage='https://phoenix.test/projects?timeRangeKey=30d';
  const catalog={id:1,projects:[{id:1,name:'Runtime'},{id:2,name:'Other'}]};
  const server={project:503,report:fixture};
  const reports=[];
  t.mock.method(globalThis,'fetch',async path=>{
    const url=new URL(path,ui.location);
    if (url.pathname==='/_popot/ax/monitor/report') reports.push(Object.fromEntries(url.searchParams));
    const result=await server[url.pathname.split('/').at(-1)];
    return typeof result==='number'?new Response(null,{status:result}):Response.json(result);
  });
  let now=0;
  t.mock.method(Date,'now',()=>now);
  async function advance(seconds) {
    now+=seconds*1000;
    await ui.view.tick();
    await setImmediate();
  }
  assert.equal(ui.view.interval,1000);
  assert.equal(ui.entry.hidden,true);
  ui.location.href=projectPage;
  await advance(1);
  server.project=catalog;
  await advance(2);
  assert.equal(ui.entry.hidden,true);
  await advance(2);
  assert.equal(ui.entry.hidden,false);
  assert.equal(ui.dialog.open,false);
  ui.entry.onclick();
  ui.entry.onclick();
  assert.equal(ui.dialog.open,true);
  assert.equal(ui.location.hash,'#runtime-monitor/1');
  assert.match(ui.content.innerHTML,/Reading Phoenix/);
  await setImmediate();
  assert.match(ui.content.innerHTML,/Completed runs/);
  assert.match(ui.state.textContent,/Runtime .* UTC/);
  ui.tab(ui.buttons[1]);
  ui.tab({textContent:''});
  assert.equal(ui.buttons[1]['aria-pressed'],'true');
  assert.equal(ui.buttons[0]['aria-pressed'],'false');
  ui.change({id:'focus',value:'tokens'});
  assert.ok(ui.content.innerHTML.includes('<option value="tokens" selected>'));
  assert.deepEqual(reports,[{window:'86400',...projectFilters(1,1)}]);
  ui.close.onclick();
  assert.equal(ui.dialog.open,false);
  assert.equal(ui.location.href,projectPage);

  async function openProject(id=1) {
    ui.location.hash='#runtime-monitor/'+id;
    await advance(1);
  }
  t.beforeEach(async ()=>{
    if (ui.dialog.open) ui.close.onclick();
    ui.blur();
    ui.doc.hidden=false;
    ui.location.href=projectPage;
    server.report=fixture;
    reports.length=0;
    await advance(31);
  });

  await t.test('a shared link to a removed project offers another project without a report request', async ()=>{
    await openProject(999);
    assert.equal(ui.dialog.open,true);
    assert.equal(ui.state.textContent,'Project unavailable');
    assert.match(ui.filters.innerHTML,/value="999" selected>Project unavailable/);
    assert.match(ui.content.innerHTML,/no longer exists/);
    assert.equal(reports.length,0);
  });

  await t.test('startup retries after three seconds and stale snapshots explain delayed updates', async ()=>{
    server.report={state:'starting'};
    await openProject();
    assert.equal(ui.state.textContent,'Runtime');
    assert.match(ui.content.innerHTML,/Reading Phoenix/);
    server.report={...fixture,state:'stale',history_loading:true,invalid:2,judge_error:true};
    await advance(2);
    assert.equal(reports.length,1);
    await advance(1);
    assert.match(ui.content.innerHTML,/Percentiles over time/);
    assert.match(ui.warning.innerHTML,/Loading the previous 7 days/);
    assert.match(ui.warning.innerHTML,/Collection delayed/);
    assert.match(ui.warning.innerHTML,/Skipped 2 malformed traces/);
    assert.match(ui.warning.innerHTML,/Local judge unavailable/);
  });

  await t.test('origin and project changes reset scoped filters and preserve the time window', async ()=>{
    await openProject();
    ui.change({name:'window',value:'3600'});
    ui.change({name:'role',value:trace.role});
    ui.change({name:'model',value:trace.model});
    ui.change({name:'tool',value:'bash'});
    assert.deepEqual(reports.at(-1),{window:'3600',project:'1',origin:'direct',role:trace.role,model:trace.model,tool:'bash'});
    const blur=t.mock.fn(ui.blur);
    ui.change({name:'origin',value:'schedule',blur});
    assert.equal(blur.mock.callCount(),1);
    assert.deepEqual(reports.at(-1),{window:'3600',...projectFilters(1,1),origin:'schedule'});
    await setImmediate();
    assert.equal(ui.warning.innerHTML,'');
    ui.change({name:'role',value:trace.role});
    server.report={...fixture,project:2,runtime:false};
    ui.change({name:'project',value:'2'});
    assert.match(ui.content.innerHTML,/Updating/);
    await setImmediate();
    assert.deepEqual(reports.at(-1),{window:'3600',...projectFilters(2,1)});
    assert.equal(ui.location.hash,'#runtime-monitor/2');
    assert.match(ui.filters.innerHTML,/Evals/);
    assert.match(ui.state.textContent,/Other/);
  });

  await t.test('a late error cannot replace a newer report or redraw a focused filter', async ()=>{
    await openProject();
    const slow=Promise.withResolvers();
    server.report=slow.promise;
    ui.change({name:'model',value:trace.model});
    server.report={...clean,roles:['new']};
    ui.change({name:'role',value:'new'});
    await setImmediate();
    assert.match(ui.content.innerHTML,/Building a baseline/);
    assert.doesNotMatch(ui.filters.innerHTML,/value="new"/);
    slow.resolve(404);
    await setImmediate();
    assert.match(ui.content.innerHTML,/Building a baseline/);
    ui.blur();
    await advance(31);
    assert.match(ui.filters.innerHTML,/value="new" selected/);
  });

  await t.test('hidden pages stop polling and resume with distinct session and deletion warnings', async ()=>{
    await openProject();
    ui.doc.hidden=true;
    const before=reports.length;
    await advance(31);
    assert.equal(reports.length,before);
    ui.doc.hidden=false;
    server.report=503;
    await advance(1);
    assert.match(ui.warning.innerHTML,/Retrying in 30s/);
    server.report=404;
    await advance(30);
    assert.match(ui.content.innerHTML,/no longer exists/);
    ui.location.href='https://phoenix.test/home#settings';
    await advance(1);
    assert.equal(ui.dialog.open,false);
    assert.equal(ui.location.hash,'#settings');
    assert.equal(ui.entry.hidden,true);
  });
});
