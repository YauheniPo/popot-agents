// Same-origin dashboard for the pinned Phoenix runtime project.
import {attachMetricHelp, metricHelp} from './metric-help.mjs';

const groups = {
  Performance: ['duration', 'llm_latency', 'tool_latency'],
  Efficiency: ['tokens', 'steps', 'llm_requests', 'tool_calls', 'commands'],
  Reliability: ['failure_rate', 'errors', 'timeouts', 'retries', 'failed_commands'],
  Repetition: ['repeated', 'consecutive'],
  Delegation: ['children', 'wait'],
  Costs: ['cost', 'judge_cost', 'judge_tokens', 'judge_duration'],
  Quality: ['task_completion', 'completeness', 'recovery', 'false_completion'],
};
const labels = {
  runs:'Completed runs', flagged:'Flagged tasks', reviewed:'Reviewed',
  n:'n', mean:'Mean', p50:'p50', p95:'p95', p99:'p99', max:'Max', prior:'7d · n', ref:'7d ref', change:'Change',
  priced:'Priced calls', known:'Known cost', mean_cost:'Mean / call', p95_cost:'p95 / call',
  duration: 'Task duration', llm_latency: 'LLM latency', tool_latency: 'Tool latency', tokens: 'Task tokens',
  steps: 'Steps', llm_requests: 'LLM calls', tool_calls: 'Tool calls', commands: 'Bash runs',
  failure_rate: 'Task failure rate', errors: 'Call errors', timeouts: 'Timeouts', retries: 'LLM retries',
  failed_commands: 'Failed commands', repeated: 'Repeated inputs', consecutive: 'Longest loop',
  children: 'Child agents', wait: 'Delegation wait', cost: 'Task cost', judge_cost: 'Judge cost',
  judge_tokens: 'Judge tokens', judge_duration: 'Judge latency', task_completion: 'Task completion',
  completeness: 'Completeness', recovery: 'Recovery', false_completion: 'False completion',
  failed: 'Agent error', loop: 'Loop ≥ 5', incomplete: 'Task not completed', unrecovered: 'Recovery failed',
};
const help = {
  runs: ['Число завершённых корневых запусков за период. Делегаты входят в свой запуск.', 'Finished root runs in the selected window. Children count as part of their parent run.'],
  flagged: ['Число задач хотя бы с одним сигналом. Каждая задача учитывается один раз.', 'Distinct tasks with one or more signals, counted once each.'],
  reviewed: ['Число задач с сохранённой оценкой, включая неопределённые ответы.', 'Tasks with a saved review, including unknown verdicts.'],
  n: ['Число известных значений за период. Пропуски исключены.', 'Number of observations in this window, excluding missing values.'],
  mean: ['Сумма известных значений, делённая на их число.', 'Sum of known values divided by their count.'],
  max: ['Наибольшее известное значение за период.', 'Largest known observation in the window.'],
  prior: ['Число наблюдений за 7 дней перед выбранным периодом.', 'Observation count for the seven days before this window.'],
  ref: ['За предыдущие 7 дней берётся p95, для долей — среднее.', 'Previous seven days’ p95, or mean for rates.'],
  change: ['Изменение p95 к базе в процентах. Для долей — разница средних в процентных пунктах.', 'Relative change in p95 versus baseline. Rates show the difference in means in percentage points.'],
  priced: ['Число вызовов с известной ценой и общее число вызовов модели.', 'Model calls with reported prices and total calls.'],
  known: ['Сумма известных цен вызовов модели в USD. Вызовы без цены исключены.', 'Sum of reported model call costs in USD, excluding unpriced calls.'],
  mean_cost: ['Средняя цена вызова модели среди вызовов с известной ценой.', 'Mean cost of model calls with reported prices.'],
  p95_cost: ['Цена, которую не превышают как минимум 95% вызовов с известной ценой.', 'Cost at or below which at least 95% of priced calls fall.'],
  duration: ['Время от старта до завершения корневого спана, без судьи.', 'Elapsed time of the root span, excluding judging.'],
  llm_latency: ['Длительность одного запроса к модели, включая повторы как отдельные вызовы.', 'Duration per model request, including separate retries.'],
  tool_latency: ['Время одного вызова инструмента, без обнаружения MCP.', 'Duration per tool call, excluding MCP discovery.'],
  tokens: metricHelp('total_tokens'), steps: metricHelp('steps'), llm_requests: metricHelp('workflow.llm_requests'),
  tool_calls: metricHelp('workflow.tool_calls'), commands: ['Все запуски bash. Цепочка команд считается один раз.', 'All bash calls. A compound script counts once.'],
  failure_rate: ['Доля корневых спанов со статусом ERROR.', 'Fraction of root spans with ERROR status.'],
  errors: ['Запросы LLM и инструменты со статусом ERROR или isError. Каждый вызов учитывается один раз.', 'LLM and tool calls with ERROR status or isError. Counted once per call.'],
  timeouts: ['Явные таймауты запросов модели и инструментов.', 'Recorded model and tool timeouts per task.'],
  retries: metricHelp('model_retries'), failed_commands: metricHelp('failed_commands'),
  repeated: ['Вызовы с теми же аргументами у того же агента и инструмента после первого.', 'Calls after the first with the same agent, tool and arguments.'],
  consecutive: ['Самая длинная серия одинаковых вызовов подряд у одного агента.', 'Longest consecutive run of identical tool inputs per agent.'],
  children: ['Число дочерних спанов AGENT на задачу.', 'Child AGENT spans per root task.'],
  wait: ['Суммарное время внутри delegate_task и await_tasks без двойного учёта пересечений.', 'Time inside delegate_task and await_tasks, merging overlapping intervals.'],
  cost: metricHelp('cost_usd'), judge_tokens: metricHelp('judge_tokens'),
  judge_duration: ['Время одного анализа задачи судьёй.', 'Time spent judging one workflow.'],
  judge_cost: ['Стоимость проверки в USD, если известна цена запроса судьи.', 'Judge cost in USD where reported.'],
  task_completion: ['Оценка достижения цели судьёй, от 0 до 1.', 'Judge score for meeting the goal, from 0 to 1.'],
  completeness: metricHelp('completeness'), recovery: metricHelp('recovery'), false_completion: metricHelp('popot.false_completion'),
};
const escape = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'})[c]);
for (const p of [50,95,99]) {
  help['p'+p]=[`Значение, которое не превышают как минимум ${p}% наблюдений. Используется ближайший ранг.`,
    `At least ${p}% of observations are at or below this value, using nearest rank.`];
}
const metric = (key, label=labels[key]) => `<span tabindex="0" class="metric" data-metric="${key}">${label}</span>`;

export function installRuntimeHelp(dialog) {
  return attachMetricHelp(dialog, target => {
    const anchor=target.closest('[data-metric]');
    if (!anchor) return;
    const {metric:key, stat, point}=anchor.dataset;
    const details=stat ? ' · '+labels[stat] : point ? ' · '+point : '';
    const text=stat ? help[key].map((line,i)=>line+' '+help[stat][i]) : help[key];
    return {anchor, name:labels[key]+details, text};
  });
}
const num = (n, digits=2) => n.toLocaleString('en-US', {maximumFractionDigits: digits});
const time = (ts, date=false) => new Date(ts*1000).toISOString().slice(date ? 5 : 11, 16).replace('T', ' ');
const quality = key => groups.Quality.includes(key);
const rate = key => quality(key) || key === 'failure_rate';
const statistic = key => rate(key) ? 'mean' : 'p95';
export function value(key, n) {
  if (n == null) return '—';
  if (rate(key)) return num(n*100, 1) + '%';
  if (key.endsWith('cost')) return '$' + num(n,6);
  if (groups.Performance.includes(key) || key === 'judge_duration' || key === 'wait') {
    if (n > 0 && n < 1) return num(n*1000,1) + ' ms';
    return n >= 60 ? num(n/60,1) + ' min' : num(n) + ' s';
  }
  return num(n);
}

function delta(key, row) {
  const stat = statistic(key);
  const old = row.baseline[stat], current = row[stat];
  if (old == null || current == null || (!old && !rate(key))) return '—';
  const d = rate(key) ? 100*(current-old) : 100*(current-old)/old;
  const good = quality(key) && key !== 'false_completion' ? d > 0 : d < 0;
  return `<span class="${d === 0 ? '' : good ? 'ok' : 'warn'}">${d > 0 ? '+' : ''}${num(d,1)}${rate(key) ? ' pp' : '%'}</span>`;
}

const colors = {p50:'#64debe', p95:'#9da5ff', p99:'#ffb967', mean:'#64debe'};
function chart(key, row, end, window) {
  const stats = rate(key) ? ['mean'] : ['p50','p95','p99'];
  const start = end-window;
  const old = row.baseline[statistic(key)];
  const ceiling = rate(key) ? 1 : Math.max(0.000001, old, ...row.trend.flatMap(r => stats.map(s => r[s])));
  const x = i => 14+(i+.5)*442/row.trend.length;
  const y = n => 132-114*n/ceiling;
  const label = i => time(start+window*i/row.trend.length, window > 86400);
  const lines = stats.map(stat => {
    let line = '', points = '', pen = 'M';
    row.trend.forEach((r,i) => {
      if (!r.n) { pen='M'; return; }
      const xx=x(i), yy=y(r[stat]);
      line += `${pen}${xx},${yy}`;
      points += `<circle cx="${xx}" cy="${yy}" r="2.8" />`;
      pen='L';
    });
    return `<g fill="${colors[stat]}"><path d="${line}" fill="none" stroke="${colors[stat]}" stroke-width="2"/>${points}</g>`;
  }).join('');
  const spikes=row.trend.map((r,i)=>r.spikes?`<circle cx="${x(i)}" cy="7" r="3.5" fill="#ff776e"/>`:'').join('');
  const tips=row.trend.map((r,i) => {
    const point=[label(i)+' UTC', 'n '+r.n, ...stats.map(s=>s+' '+value(key,r[s]))];
    if (r.spikes) point.push('flagged tasks '+r.spikes);
    return `<rect x="${x(i)-9}" y="0" width="18" height="144" class="hover" data-metric="${key}" data-point="${escape(point.join(' · '))}"/>`;
  }).join('');
  return `<article><header><b>${metric(key)}</b><small><span data-metric="n">n ${row.n}</span> · <span data-metric="change">${delta(key,row)}</span></small></header>
    <div class="legend">${stats.map(s=>`<span data-metric="${key}" data-stat="${s}" style="color:${colors[s]}">● ${s}  ${value(key,row[s])}</span>`).join('')}</div>
    ${row.n ? `<svg viewBox="0 0 470 150" role="img" aria-label="${labels[key]} trend">
      <path d="M14 18H456 M14 75H456 M14 132H456" stroke="var(--line)"/>
      ${old == null ? '' : `<path d="M14 ${y(old)}H456" stroke="#8793ad" stroke-dasharray="4 5"/>`}
      ${lines}${spikes}${tips}</svg>` : '<div class="blank">No observations</div>'}
    <footer>${label(0)} <span data-metric="ref">7d · ${value(key,old)}</span> ${time(end,window>86400)}</footer></article>`;
}

function table(headers, rows, columns=[], keys=[]) {
  function attributes(i,j) {
    const key=keys[i] || columns[j];
    if (!key) return '';
    const stat=keys[i] && columns[j] ? ` data-stat="${columns[j]}"` : '';
    return ` data-metric="${key}"${stat}`;
  }
  return `<div class="table"><table><thead><tr>${headers.map((h,j)=>`<th>${columns[j]?metric(columns[j],h):h}</th>`).join('')}</tr></thead>
    <tbody>${rows.map((cols,i)=>`<tr>${cols.map((c,j)=>`<td${attributes(i,j)}>${c}</td>`).join('')}</tr>`).join('')}</tbody></table></div>`;
}

function summary(keys, metrics) {
  return table(['Metric','n','Mean','p50','p95','p99','Max','7d · n','7d ref','Change'],
    keys.map(key=>{
      const r=metrics[key];
      return [metric(key), r.n, ...['mean','p50','p95','p99','max'].map(s=>value(key,r[s])),
        r.baseline.n, value(key,r.baseline[statistic(key)]), delta(key,r)];
    }), [null,'n','mean','p50','p95','p99','max','prior','ref','change'], keys);
}

function alarms(data) {
  return data.alerts.map(a=>`<p class="alarm ${a.level}"><b>${a.level.toUpperCase()}</b> ${metric(a.metric)} · ${escape([a.role,a.group].filter(Boolean).join(' / '))}
    · ${value(a.metric,a.value)} vs ${value(a.metric,a.baseline)} · ${a.horizon/3600}h · n ${a.n} · ${a.affected} tasks</p>`).join('');
}

function anomalies(data) {
  const prefix='/projects/'+globalThis.btoa('Project:'+data.project)+'/traces/';
  return alarms(data) + `<h2>Flagged tasks · ${data.affected}</h2><p>One row per task · newest 200 · a signal does not prove a failure.</p>` +
    (data.affected ? table(['Trace · UTC','Role / model','Duration','Tokens','Signals','Judge'],
    data.anomalies.map(t=>[`<a href="${prefix}${encodeURIComponent(t.id)}" target="_blank" rel="noopener">${time(t.end,true)} ↗</a><small>${escape(t.id.slice(0,12))}</small>`,
      escape(t.role)+`<small>${escape(t.model)}</small>`,value('duration',t.duration),value('tokens',t.tokens),
      `<div class="wrap">${t.reasons.map(r=>`<span class="tag">${escape(Object.hasOwn(labels,r)?labels[r]:r)}</span>`).join(' ')}</div>`,
      `<div class="wrap">${escape(t.grades.explanation || '—')}</div>`]), [null,null,'duration','tokens']) : '<div class="blank">No flagged tasks in this window</div>');
}

function scores(data, window) {
  const description=data.runtime ? 'Flagged workflows and a 5% control sample are scored separately.' :
    'Read-only view of compatible grades stored on root spans. No new reviews are started.';
  return `<h2>${data.runtime?'Local judge':'Saved grades'} · ${data.graded} of ${data.count} tasks</h2>
    <p>${description} Missing and inapplicable grades are excluded.</p>` +
    (data.quality.length ? table(['Sample','Role','Model','Graded', ...groups.Quality.map(k=>labels[k])],
      data.quality.map(q=>[escape(q.sample),escape(q.role),escape(q.model),q.n,...groups.Quality.map(k=>value(k,q[k].mean)+' · n '+q[k].n)]), [null,null,null,'reviewed',...groups.Quality]) :
      '<div class="blank">No completed reviews yet</div>') +
    ['anomaly','control','saved'].map(sample=>{
      const rows=data.samples[sample];
      return rows ? `<h2>${{control:'Control',anomaly:'Flagged',saved:'Saved'}[sample]} · mean scores</h2><div class="charts">${groups.Quality.map(k=>chart(k,rows[k],data.now,window)).join('')}</div>` : '';
    }).join('');
}


export function render(data, tab, window, focus='duration') {
  if (data.state === 'starting') return '<div class="blank">Reading Phoenix traces…</div>';
  if (data.state === 'error') return '<div class="blank warn">Runtime collection unavailable. Retrying…</div>';
  if (!data.count) return `<div class="empty">
    <svg width="96" height="48" viewBox="0 0 96 48" fill="none" stroke="#64debe" stroke-width="2.5">
      <path d="M1 27H23L33 13L46 42L58 5L70 27H89"/><circle cx="91" cy="27" r="3"/></svg>
    <h2>No completed tasks in this view</h2>
    <p>Choose another project, time range or task origin.<br>New results appear automatically after the root span arrives.</p></div>`;
  const m=data.metrics;
  const keys=Object.entries(groups).filter(([g])=>g!=='Quality').flatMap(([,v])=>v);
  const reference=`<p>Previous 7 days · p95 for durations and counts, mean for rates. All times UTC. <span style="color:#ff776e">●</span> Flagged task in this interval.</p>
    ${!data.history_loading && data.history===0?'<p class="warn">Building a baseline · group alerts need 20 tasks or 50 calls per group in both periods. Individual signals are active.</p>':''}`;
  switch (tab) {
    case 'Anomalies': return anomalies(data);
    case 'Quality': return scores(data,window);
    case 'Performance': return `<header><h2>Percentiles over time</h2><select aria-label="Chart metric" id="focus">${keys.map(k=>`<option value="${k}" ${focus===k?'selected':''}>${labels[k]}</option>`).join('')}</select></header>
      ${reference}<div class="charts">${[focus,focus==='tokens'?'duration':'tokens'].map(k=>chart(k,m[k],data.now,window)).join('')}</div>
      ${Object.entries(groups).filter(([name])=>name!=='Quality').map(([name,group])=>`<h2>${name}</h2>${summary(group,m)}`).join('')}
      <h2>Reported spend by model</h2>${table(['Model','Priced calls','Known cost','Mean / call','p95 / call'],data.costs.map(r=>[
        escape(r.model),r.n+' / '+r.calls,value('cost',r.sum),value('cost',r.mean),value('cost',r.p95)]), [null,'priced','known','mean_cost','p95_cost'])}`;
    default: {
      const tiles = [['runs',num(data.count),num(data.history)+' in prior 7 days'],
        ['failure_rate',value('failure_rate',m.failure_rate.mean),num(m.failure_rate.sum)+' failed'],
        ['flagged',num(data.affected),num(data.alerts.length)+' group alerts'],
        ['reviewed',num(data.graded),data.runtime ? num(data.pending)+' queued across origins' : 'Saved grades only']];
      return `<div class="tiles">${tiles.map(([key,n,note])=>`<article data-metric="${key}">${metric(key)}<strong>${n}</strong><small>${note}</small></article>`).join('')}</div>
        ${alarms(data)}
        <h2>Latency and usage</h2>${reference}<div class="charts">${[...groups.Performance,'tokens'].map(k=>chart(k,m[k],data.now,window)).join('')}</div>
        <h2>Reliability and efficiency</h2>${summary(['tool_calls','commands','errors','timeouts','retries','failed_commands','repeated','children','wait','cost'],m)}
        <p>Open Performance for all metrics. Hover a metric for definitions in Russian and English.</p>`;
    }
  }
}

const styles=`
  :host{font:14px/1.5 system-ui,sans-serif;--line:#303846;--muted:#a3afbf;--bg:#10141c;--panel:#191f29;color:#f2f6ff;color-scheme:dark}
  *{box-sizing:border-box} button,select{cursor:pointer;font:inherit;color:inherit;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:7px 12px}
  button:hover,select:hover{border-color:#8792ab}button:focus-visible,select:focus-visible{outline:2px solid #64debe}
  #entry{display:flex;align-items:center;gap:9px;position:fixed;right:24px;bottom:22px;z-index:999;background:#143f3c;color:#e3fff9;border-color:#388b80;box-shadow:0 6px 22px #0004;padding:10px 16px;font-weight:600}
  #entry:hover{background:#1c5551}#entry[hidden]{display:none}
  dialog{padding:0;width:min(1280px,96vw);max-width:96vw;height:93vh;max-height:95vh;background:var(--bg);color:inherit;border:1px solid var(--line);border-radius:16px;box-shadow:0 20px 70px #0008;font:inherit}
  dialog[open]{display:flex;flex-direction:column}dialog::backdrop{background:#030913aa;backdrop-filter:blur(4px)}
  .head{padding:20px 28px 0;border-bottom:1px solid var(--line)}header,footer,.filters,.legend,nav{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
  header,footer{justify-content:space-between}h1{font-size:21px;font-weight:640;letter-spacing:-.4px;margin:0}
  h2{font-size:16px;margin:24px 0 10px}p,small,footer{color:var(--muted);font-size:13px;margin:6px 0 12px}
  small{display:block;margin:2px 0}main{overflow:auto;padding:20px 28px 30px;flex:1;scrollbar-gutter:stable;font-variant-numeric:tabular-nums}
  nav{margin-top:12px;gap:18px}nav button{background:none;padding:9px 0;border:0;border-bottom:2px solid transparent;border-radius:0;color:var(--muted)}
  [aria-pressed=true]{color:#64debe;border-color:#64debe}.filters{margin-bottom:20px}.filters label{flex:1;min-width:120px;color:var(--muted);font-size:12px}
  select{display:block;color:#f2f6ff;max-width:100%;margin-top:4px;width:100%;font-size:13px}#focus{width:auto}
  .charts,.tiles{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}.tiles{grid-template-columns:repeat(4,minmax(0,1fr))}
  article,.table,.empty{background:var(--panel);border:1px solid var(--line);border-radius:12px}article{padding:15px 18px}
  strong{display:block;font-size:28px;font-weight:610;letter-spacing:-.8px;margin:6px 0}.legend{margin-top:10px;font-size:13px}
  article svg{width:100%;display:block}.hover{fill:transparent}.hover:hover{fill:#fff1}footer{margin:0;font-size:12px}
  [data-metric]{cursor:help}.metric::after{content:'ⓘ';font-size:11px;color:#a3afbf;margin-left:4px}
  .metric:hover,.metric:focus-visible{color:#64debe}.metric{text-decoration:underline dotted #647084;text-underline-offset:4px}.table{overflow:auto}
  table{width:100%;border-collapse:collapse;white-space:nowrap;font-size:13px}th,td{text-align:right;padding:10px 14px}th{font-weight:500;color:var(--muted);background:#202734}
  td{border-top:1px solid var(--line)}td:first-child,th:first-child{text-align:left}tr:hover{background:#ffffff05}
  .wrap{white-space:normal;overflow-wrap:anywhere;min-width:145px;max-width:360px;text-align:left}.tag{display:inline-block;background:#ffb96716;color:#ffca88;padding:3px 6px;border-radius:5px;margin:2px 0}
  .warn{color:#ffb967}.ok,a{color:#64debe}a{text-decoration:none}a:hover{text-decoration:underline}.alarm{padding:12px;border-radius:8px;background:#ffb96713;color:#ffca88}.critical{background:#ff71691c;color:#ff998b}
  .empty,.blank{display:grid;place-items:center;align-content:center;text-align:center;padding:24px;min-height:180px;color:var(--muted)}
  .empty{min-height:45vh}.empty h2{font-size:20px;color:#f2f6ff}.status{display:flex;gap:14px;align-items:center}#close{font-size:20px;line-height:1;padding:7px 10px}
  @media(max-width:800px){.charts{grid-template-columns:1fr}.tiles{grid-template-columns:repeat(2,minmax(0,1fr))}
    main,.head{padding:14px} .head{padding-bottom:0}nav{gap:12px;font-size:13px}h1{font-size:18px}.filters{gap:8px}}
`;

const tabs=['Overview','Performance','Anomalies','Quality'];
const base='/_popot/ax/monitor/';
async function get(path) {
  const response=await fetch(base+path,{cache:'no-store'});
  if (!response.ok) throw new Error(String(response.status));
  return response.json();
}

export function projectFromPage(catalog, pathname, hash) {
  const explicit=/^#runtime-monitor\/(\d+)$/.exec(hash);
  if (explicit) return Number(explicit[1]);
  const match=/^\/(?:dashboards\/)?projects\/([^/]+)/.exec(pathname);
  if (match) {
    const id=catalog.projects.find(p=>[globalThis.btoa('Project:'+p.id),encodeURIComponent(globalThis.btoa('Project:'+p.id))].includes(match[1]));
    if (id) return id.id;
  }
  return catalog.id ?? catalog.projects[0]?.id;
}

export function projectFilters(id, runtime) {
  return {project:String(id),origin:id===runtime?'direct':'all',role:'',model:'',tool:''};
}

function install(doc) {
  const view=doc.defaultView;
  const host=doc.createElement('div');
  doc.body.append(host);
  const shadow=host.attachShadow({mode:'open'});
  shadow.innerHTML=`<style>${styles}</style><button id="entry" hidden>
    <svg width="19" height="18" viewBox="0 0 19 18" fill="none" stroke="#64debe" stroke-width="1.8"><path d="M0 9H4L7 3L11 15L14 9H19"/></svg>Runtime Monitoring</button>
    <dialog aria-label="Runtime Monitoring"><div class="head"><header>
      <h1>Runtime Monitoring</h1><div class="status"><small id="state"></small><button aria-label="Close" id="close">×</button></div>
    </header><nav>${tabs.map(tab=>`<button>${tab}</button>`).join('')}</nav></div>
    <main><div class="filters"></div><div id="warning"></div><section></section></main></dialog>`;
  const find=s=>shadow.querySelector(s);
  const dialog=find('dialog'), entry=find('#entry'), content=find('section');
  const hideHelp=installRuntimeHelp(dialog);
  let tab=tabs[0], focus='duration', data, catalog, next=0, seq=0, retry=0;
  const filters={window:'86400'};
  const current=()=>catalog.projects.find(p=>String(p.id)===filters.project);
  const title=()=>current()?.name ?? 'Project unavailable';
  function selectProject(id) {
    Object.assign(filters,projectFilters(id,catalog.id));
    data=null;
    find('#state').textContent=title();
    find('#warning').textContent='';
    view.history.replaceState(view.history.state,'','#runtime-monitor/'+id);
    fields();
  }
  function fields() {
    const options=catalog.projects.map(p=>[String(p.id),p.name]);
    if (!current()) options.unshift([filters.project,'Project unavailable']);
    const choices={
      project:['Project',options],
      window:['Time range',[['3600','Last hour'],['86400','Last 24 hours'],['604800','Last 7 days']]],
      origin:['Task origin',[['all','All origins'],['direct','Direct'],['schedule','Scheduled'],['github_mcp_probe','MCP probes'],
        ...(catalog.id===Number(filters.project)?[]:[['eval','Evals'],['other','Other traces']])]],
      role:['Root role',[]],model:['Primary model',[]],tool:['Tasks using tool',[]],
    };
    find('.filters').innerHTML=Object.entries(choices).map(([k,[title,opts]])=>{
      if (!opts.length) opts=[['','All'],...Array.from(new Set([...(data?.[k+'s']||[]),filters[k]])).filter(Boolean).map(s=>[s,s])];
      return `<label>${title}<select name="${k}">${opts.map(([v,label])=>`<option value="${escape(v)}" ${filters[k]===v?'selected':''}>${escape(label)}</option>`).join('')}</select></label>`;
    }).join('');
  }
  function draw() {
    hideHelp();
    for (const button of shadow.querySelectorAll('nav button')) button.setAttribute('aria-pressed',String(tab===button.textContent));
    if (data) content.innerHTML=render(data,tab,Number(filters.window),focus);
  }
  async function refresh() {
    const id=++seq;
    next=Date.now()+30000;
    try {
      if (!current()) {
        content.textContent='This project no longer exists. Choose a different project.';
        return;
      }
      const result=await get('report?'+new URLSearchParams(filters));
      if (id!==seq || !dialog.open) return;
      data=result;
      const warnings=[];
      if (data.state==='starting' || data.refreshing) next=Date.now()+3000;
      if (data.history_loading) warnings.push('Loading the previous 7 days. Comparisons will update automatically.');
      if (data.state==='stale') warnings.push('Collection delayed · showing the last successful snapshot.');
      if (data.invalid) warnings.push(`Skipped ${data.invalid} malformed traces across all origins.`);
      if (data.judge_error) warnings.push('Local judge unavailable · queued reviews will retry.');
      find('#warning').innerHTML=warnings.map(s=>`<p class="alarm">${s}</p>`).join('');
      find('#state').textContent=title()+(data.now?' · '+time(data.now,true)+' UTC · 30s':'');
      if (!find('.filters').contains(shadow.activeElement) || shadow.activeElement?.name==='project') fields();
      draw();
    } catch (error) {
      if (id!==seq) return;
      if (error.message==='404') {
        data=null;
        content.textContent='This project no longer exists. Choose a different project.';
        retry=0;
        return;
      }
      find('#warning').innerHTML='<p class="alarm">Cannot refresh monitoring. Check your Phoenix session. Retrying in 30s.</p>';
    }
  }
  function open() {
    if (dialog.open) return;
    selectProject(projectFromPage(catalog,view.location.pathname,view.location.hash));
    draw();
    content.textContent='Reading Phoenix traces…';
    dialog.showModal();
    refresh();
  }
  entry.onclick=open;
  find('#close').onclick=()=>dialog.close();
  dialog.onclose=()=>{
    ++seq;
    if (view.location.hash.startsWith('#runtime-monitor')) view.history.replaceState(view.history.state,'',view.location.pathname+view.location.search);
  };
  find('nav').onclick=e=>{
    if (!tabs.includes(e.target.textContent)) return;
    tab=e.target.textContent;
    find('main').scrollTop=0;
    draw();
  };
  find('main').onchange=e=>{
    if (e.target.id==='focus') {focus=e.target.value; draw();return;}
    if (e.target.name==='project') selectProject(Number(e.target.value));
    else filters[e.target.name]=e.target.value;
    if (e.target.name==='origin') {
      Object.assign(filters,{role:'',model:'',tool:''});
      e.target.blur();
    }
    hideHelp();
    data=null;
    content.textContent='Updating…';
    refresh();
  };
  async function tick() {
    const {pathname,hash}=view.location;
    const match=/^\/(?:dashboards\/)?projects(?:\/|$)/.test(pathname);
    if (match && !doc.hidden && Date.now()>retry) {
      retry=Date.now()+30000;
      try {
        catalog=await get('project');
        if (dialog.open && !find('.filters').contains(shadow.activeElement)) fields();
      } catch {
        retry=Date.now()+3000;
      }
    }
    const show=match && catalog?.projects.length;
    entry.hidden=!show;
    if (!show && dialog.open) dialog.close();
    if (show && /^#runtime-monitor(?:\/\d+)?$/.test(hash) && !dialog.open) open();
    if (dialog.open && !doc.hidden && Date.now()>=next) refresh();
  }
  view.setInterval(tick,1000);
  tick();
}
if (globalThis.document) install(globalThis.document);
