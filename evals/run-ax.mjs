export function datasetId(path) {
  const match = /^\/datasets\/([^/]+)(?:\/(?:experiments|examples|evaluators|metrics|versions|splits))?\/?$/.exec(path);
  if (!match) return null;
  try {
    const id = decodeURIComponent(match[1]);
    return /^[a-zA-Z0-9+/]+=*$/.test(id) ? id : null;
  } catch {
    return null;
  }
}

export function selection(agent, judge, count, repeats) {
  return {trials: count * repeats, external: [agent, judge].some(m => !m.startsWith('ollama-local/'))};
}

function quantity(n, noun) {
  return n + ' ' + noun + (n === 1 ? '' : 's');
}

export function trialSummary(count, repeats, limit) {
  if (!count) return 'Select at least one task';
  if (count > limit) return 'Select at most ' + limit + ' tasks';
  if (!Number.isInteger(repeats) || repeats < 1) {
    return 'Enter a whole number of repetitions from 1 to ' + Math.floor(limit / count);
  }
  const total = quantity(count * repeats, 'trial');
  if (count * repeats > limit) return total + ' exceed the limit of ' + limit;
  return quantity(count, 'task') + ' × ' + quantity(repeats, 'repetition') + ' = ' + total;
}

export function bindingOptions(bindings, definitions, sandboxes) {
  const result = {llm:[], code:[]};
  for (const binding of bindings) {
    const def = definitions.find(d => d.id === binding.evaluator_id && d.type === binding.evaluator_type);
    if (!def) continue;
    const outputs = (binding.output_configs ?? def.output_configs).map(c => c.name);
    if (def.type === 'llm' && outputs.includes('task_completion')) result.llm.push(binding);
    if (def.type === 'code' && def.language === 'PYTHON' && sandboxes.includes(def.sandbox_config_id) &&
      ['success','functional_success','false_completion'].every(k => outputs.includes(k))) result.code.push(binding);
  }
  return result;
}

const endpoint = '/_popot/ax';
const objective = 'popot-objective-v1';
const bindingsPath = id => '/v1/datasets/' + encodeURIComponent(id) + '/evaluators';

async function pages(url) {
  const items = [];
  let cursor;
  do {
    const page = await api(url + (cursor ? '?cursor=' + encodeURIComponent(cursor) : ''));
    items.push(...page.data);
    cursor = page.next_cursor;
  } while (cursor);
  return items;
}

async function datasetBindings(id) {
  const [bindings, configs] = await Promise.all([pages(bindingsPath(id)), pages('/v1/sandbox_configs')]);
  const ids = new Set(bindings.filter(b => ['llm','code'].includes(b.evaluator_type)).map(b => b.evaluator_id));
  const definitions = await Promise.all([...ids].map(async key =>
    (await api('/v1/evaluators/' + encodeURIComponent(key))).data));
  const sandboxes = configs.filter(s => s.backend_type === 'MONTY' && s.is_usable).map(s => s.id);
  return bindingOptions(bindings,definitions,sandboxes);
}

async function api(url, body, retry = true) {
  const response = await fetch(url, {
    method: body ? 'POST' : 'GET', cache: 'no-store', credentials: 'same-origin',
    headers: {'Content-Type':'application/json'}, body: body && JSON.stringify(body),
  });
  if (response.ok) return response.json();
  // Phoenix can still be renewing the browser session on page load. Never replay a launch.
  if (response.status === 401 && !body && retry) {
    await new Promise(resolve => setTimeout(resolve, 1500));
    return api(url, undefined, false);
  }
  const result = response.headers.get('content-type')?.includes('application/json') ? await response.json() : {};
  const message = response.status === 401 ? 'Reload Phoenix to renew your session, then reopen Run AX.' :
    typeof result.detail === 'string' ? result.detail : 'Phoenix request failed (HTTP ' + response.status + ').';
  const error = new Error(message);
  error.status = response.status;
  throw error;
}

const paths = {
  flask: 'M9 3h6m-5 0v7L4 19a1.4 1.4 0 0 0 1.2 2h13.6a1.4 1.4 0 0 0 1.2-2l-6-9V3M8 14h8',
  close: 'M6 6l12 12M6 18 18 6',
  arrow: 'M6 18 18 6M7 6h11v11',
  down: 'm6 9 6 6 6-6',
  tasks: 'M9 5h12M9 12h12M9 19h12M3 5h1M3 12h1M3 19h1',
  settings: 'M3 7h3m4 0h11M3 17h11m4 0h3M10 7a2 2 0 1 1-4 0 2 2 0 1 1 4 0m8 10a2 2 0 1 1-4 0 2 2 0 1 1 4 0',
  checks: 'm3 6 2 2 4-4m-6 12 2 2 4-4m4-8h8m-8 10h8',
};

function icon(name) {
  return `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${paths[name]}"/></svg>`;
}

const styles = `
  :host {
    font:14px/1.45 system-ui,sans-serif;color-scheme:light;
    --accent:#6841cf;--link:#633ac8;--line:#e4e3eb;--border:#ceccd8;--dim:#625f72;
    --hover:#f1f0f6;--tint:#f5f2ff;--fg:#20202a;--bg:white;--surface:#fafafd;--error:#ae321f;
  }
  :host([dark]) {
    color-scheme:dark;--accent:#7050d4;--link:#bdaaff;--line:#39393f;--border:#4b4b55;--dim:#b1b1be;
    --hover:#323239;--tint:#312b46;--fg:#f4f4f6;--bg:#222226;--surface:#1c1c20;--error:#ffada2;
  }
  * {box-sizing:border-box;min-width:0}
  [hidden] {display:none!important}
  :focus-visible {outline:2px solid var(--link);outline-offset:2px}
  dialog {
    color:var(--fg);background:var(--bg);border:1px solid var(--border);border-radius:15px;
    padding:0;width:940px;max-width:calc(100vw - 32px);max-height:none;overflow:hidden;
    box-shadow:0 20px 70px #08071855;overflow-wrap:anywhere;
  }
  dialog::backdrop {background:#0b09168c}
  form {display:flex;flex-direction:column;margin:0;max-height:calc(100dvh - 34px)}
  header,footer,.row,h3,button,a,.inline {display:flex;align-items:center;gap:8px}
  header,footer,.row {justify-content:space-between}
  header,footer {padding:17px 24px;flex:none;gap:16px}
  header {border-bottom:1px solid var(--line)}
  footer {border-top:1px solid var(--line);background:var(--surface)}
  footer .inline {flex:none;white-space:nowrap}
  h2,h3,p {margin:0}
  h2 {font-size:20px;letter-spacing:-.55px;line-height:1.35}
  h3 {font-size:15px;letter-spacing:-.2px;font-weight:650}
  svg {flex:none}
  h3 svg {color:var(--dim);width:18px;height:18px}
  .mark {padding:10px;background:var(--tint);color:var(--link);border-radius:11px;display:flex}
  .mark svg {width:23px;height:23px}
  .heading {flex:1}
  p,small,#count,.role,#all {color:var(--dim);font-size:13px;font-weight:400}
  .heading p {margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  a {color:var(--link);text-decoration:none;font-size:13px;gap:3px;font-weight:500}
  a:hover {text-decoration:underline}
  a svg {height:14px;width:14px}
  select,input,button {font:inherit;color:inherit}
  button,select,input[type=checkbox],label:has(input[type=checkbox]) {cursor:pointer}
  button,select,.stepper {
    background:var(--bg);border:1px solid var(--border);border-radius:8px;height:37px;
    padding:0 12px;font-size:13px;font-weight:550;justify-content:center;
  }
  button:enabled:hover,.task:hover {background:var(--hover)}
  button:disabled {opacity:.5;cursor:default}
  .primary {background:var(--accent);border-color:transparent;color:white;padding:0 16px;font-weight:600}
  .primary:enabled:hover {background:var(--accent);filter:brightness(1.12)}
  .primary::before {content:'';border-block:5px solid transparent;border-left:8px solid currentColor}
  #open {position:fixed;right:26px;bottom:26px;box-shadow:0 3px 14px #2c165738;z-index:100;height:41px;border-radius:22px}
  .quiet {background:none;border:none;color:var(--dim);padding:0;width:32px;height:32px;flex:none}
  .quiet:hover {color:var(--fg)}
  #close svg {width:20px;height:20px}
  main {overflow:auto;overscroll-behavior:contain}
  .columns {display:grid;grid-template-columns:minmax(0,1.12fr) minmax(0,1fr)}
  section {padding:21px 24px;display:flex;flex-direction:column;gap:15px}
  section+section {border-left:1px solid var(--line)}
  input[type=checkbox] {margin:0;accent-color:var(--accent);width:16px;height:16px;flex:none}
  #count {letter-spacing:normal}
  #tasks {border:1px solid var(--line);border-radius:10px;overflow:auto;max-height:max(408px,53dvh)}
  .task+.task {border-top:1px solid var(--line)}
  .task {padding:0 8px 0 14px;gap:6px;flex-wrap:wrap;row-gap:0}
  .task:has(:checked) {background:var(--tint)}
  .task label {flex:1;padding:11px 0;gap:12px}
  .task label>span {flex:1}
  .task strong {font-weight:600;font-size:14px}
  .role {font-size:12px}
  .task small {display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:3px}
  .task:has(:disabled) {opacity:.7}
  .task:has(:disabled) label {cursor:default}
  .task p {width:100%;padding:0 12px 14px 28px;line-height:1.6;white-space:pre-wrap;color:var(--fg)}
  .task:has([aria-expanded=true]) small {display:none}
  [aria-expanded=true] svg {transform:rotate(180deg)}
  .field,#reps {font-weight:550;font-size:13px}
  .field {display:grid;gap:6px}
  select {width:100%;font-weight:400;font-size:14px;background:var(--surface);text-overflow:ellipsis}
  .model {
    position:relative;display:flex;align-items:center;justify-content:space-between;gap:8px;
    background:var(--surface);font-size:14px;font-weight:400;border:1px solid var(--border);
    border-radius:8px;padding:8px 11px;
  }
  .model svg {color:var(--dim)}
  .model select {position:absolute;inset:0;opacity:0;height:100%}
  .model:has(:focus-visible) {outline:2px solid var(--link);outline-offset:2px}
  .model:hover,select:hover,.stepper:hover {border-color:var(--dim)}
  .stepper {padding:0;gap:0;background:var(--surface)}
  .stepper button {font-size:18px;font-weight:400}
  #repeat {appearance:textfield;width:46px;background:none;border:0;text-align:center;padding:0;font-size:14px}
  #repeat::-webkit-inner-spin-button,#repeat::-webkit-outer-spin-button {appearance:none;margin:0}
  .evaluators {border-top:1px solid var(--line);padding-top:16px;margin-top:2px}
  .binding .row {flex-wrap:wrap;gap:4px 10px}
  .binding label {font-size:13px;font-weight:550}
  .binding p {margin-top:3px}
  .binding select {margin-top:6px}
  #consent {padding:10px 12px;border:1px solid #bd914a;border-radius:8px;font-size:13px}
  #status,#error:not(:empty),#loading {padding:12px 24px;background:var(--surface);font-size:13px}
  #status {border-bottom:1px solid var(--line);max-height:16dvh;overflow:auto;flex:none}
  #error:not(:empty) {border-top:1px solid var(--line);max-height:16dvh;overflow:auto}
  #error,#summary[data-invalid],#runtime[data-action] {color:var(--error)}
  #summary {font-size:14px;font-weight:600}
  #runtime {font-size:12px;margin-top:2px}
  @media(max-width:800px) {
    .columns {grid-template-columns:minmax(0,1fr)}
    section+section {border-left:0;border-top:1px solid var(--line)}
    #tasks {max-height:none;overflow:clip}
    dialog {width:560px}
  }
  @media(max-width:560px) {
    dialog {max-width:calc(100vw - 16px)}
    form {max-height:calc(100dvh - 18px)}
    header,footer,section {padding:14px 16px;gap:12px}
    header {display:grid;grid-template-columns:1fr auto;gap:4px}
    #close {grid-area:1/2}
    h2 {font-size:18px}
    .mark {display:none}
    .role {font-size:11px}
    .task {padding:0 4px 0 10px}
    .task label {gap:8px}
    .task .row {flex-wrap:wrap;gap:0 8px}
    footer {align-items:stretch;flex-direction:column;gap:8px}
    #submit {flex:1}
    #summary {font-size:13px}
    #status,#error:not(:empty) {padding:8px 16px}
  }
  @media(max-height:520px) {
    header,footer {padding-block:6px}
    .heading p,#runtime:not([data-action]) {display:none}
  }
`;

function mount(doc) {
  const host = doc.createElement('div');
  doc.body.append(host);
  const root = host.attachShadow({mode:'open'});
  root.innerHTML = `
    <style>${styles}</style>
    <button class="primary" id="open" hidden>Run AX</button>
    <dialog aria-labelledby="heading">
      <form>
        <header>
          <div class="mark">${icon('flask')}</div>
          <div class="heading"><h2 id="heading">Run AX experiment</h2>
            <p><span id="dataset"></span> · Latest saved version</p></div>
          <a id="results" hidden>Last results ${icon('arrow')}</a>
          <button type="button" class="quiet" aria-label="Close" id="close">${icon('close')}</button>
        </header>
        <aside id="status" role="status" hidden></aside>
        <main>
          <p id="loading" role="status">Loading tasks and settings…</p>
          <div class="columns" id="columns" hidden>
            <section aria-labelledby="tasks-title">
              <div class="row">
                <h3 id="tasks-title">${icon('tasks')} Tasks <span id="count"></span></h3>
                <label id="all" class="inline"><input type="checkbox" id="toggle"> Select all</label>
              </div>
              <div id="tasks"></div>
              <p id="empty" hidden></p>
            </section>
            <section aria-labelledby="settings-title">
              <h3 id="settings-title">${icon('settings')} Run settings</h3>
              <label class="field">Agent model<span class="model"><span id="variant-value" aria-hidden="true"></span>${icon('down')}
                <select id="variant" required></select></span></label>
              <label class="field">Judge model<span class="model"><span id="judge-value" aria-hidden="true"></span>${icon('down')}
                <select id="judge" required></select></span></label>
              <div class="row">
                <label id="reps" for="repeat">Repetitions per task</label>
                <div class="stepper inline">
                  <button type="button" class="quiet" id="less" aria-label="Decrease repetitions">−</button>
                  <input type="number" value="1" min="1" step="1" required id="repeat">
                  <button type="button" class="quiet" id="more" aria-label="Increase repetitions">+</button>
                </div>
              </div>
              <label class="inline" id="consent" hidden><input type="checkbox" id="external">
                I allow data to be sent to the selected external providers. Charges may apply.</label>
              <div class="row evaluators">
                <h3>${icon('checks')} Evaluators</h3>
                <a id="manage" target="_blank" rel="noopener">Manage ${icon('arrow')}</a>
              </div>
              <div class="binding">
                <div class="row"><label for="objective">Objective checks</label>
                  <a id="objective-link" target="_blank" rel="noopener"><span></span>${icon('arrow')}</a></div>
                <select id="objective" required></select>
                <p>Python checks the task outcome and artifacts.</p>
              </div>
              <div class="binding">
                <div class="row"><label for="evaluator">Workflow judge</label>
                  <a id="evaluator-link" target="_blank" rel="noopener"><span></span>${icon('arrow')}</a></div>
                <select id="evaluator" required></select>
                <p>The judge scores task completion and tool use.</p>
              </div>
              <button type="button" id="setup" hidden>Attach missing AX evaluators</button>
            </section>
          </div>
        </main>
        <p id="error" role="alert"></p>
        <footer>
          <div><div id="summary" role="status"></div>
            <p id="runtime" role="status"></p></div>
          <div class="inline">
            <button type="button" id="cancel">Cancel</button>
            <button class="primary" id="submit" disabled>Run experiment</button>
          </div>
        </footer>
      </form>
    </dialog>`;
  const el = id => root.getElementById(id);
  const dialog = root.querySelector('dialog');
  const form = root.querySelector('form');
  let active, config, watching, busy = false, sending = false, ticker;
  const inputs = () => [...el('tasks').querySelectorAll('input:enabled')];
  const selected = () => inputs().filter(c => c.checked).map(c => c.value);

  function showError(err) {
    el('error').textContent = err.message;
  }

  function update() {
    if (!config) return;
    const count = selected().length;
    const total = inputs().length;
    const repeat = el('repeat');
    const repeats = repeat.valueAsNumber;
    const {trials, external} = selection(config.variants[el('variant').selectedIndex].model,
      el('judge').value, count, repeats);
    for (const id of ['variant','judge']) {
      el(id + '-value').textContent = el(id).selectedOptions[0].textContent;
    }
    for (const id of ['objective','evaluator']) {
      const field = el(id);
      const link = el(id + '-link');
      field.hidden = field.options.length < 2;
      link.hidden = !field.value;
      if (!field.value) continue;
      link.href = el('manage').href + '/' + encodeURIComponent(field.selectedOptions[0].dataset.binding);
      link.querySelector('span').textContent = field.hidden ? field.value : 'Edit';
    }
    el('consent').hidden = !external;
    el('external').required = external;
    el('toggle').checked = count > 0 && count === total;
    el('toggle').indeterminate = count > 0 && count < total;
    el('toggle').disabled = !total;
    el('count').textContent = count + ' of ' + total;
    repeat.max = Math.max(1, Math.floor(config.max_trials / Math.max(1, count)));
    el('less').disabled = repeats <= 1;
    el('more').disabled = repeats >= Number(repeat.max);
    el('summary').textContent = trialSummary(count, repeats, config.max_trials);
    el('summary').toggleAttribute('data-invalid', trials > config.max_trials || !repeat.validity.valid);
    const action = !el('setup').hidden ? 'Attach the missing evaluators to continue.' :
      external && !el('external').checked ? 'Confirm external model use in Run settings.' : '';
    el('runtime').toggleAttribute('data-action', !!action);
    el('runtime').textContent = action || 'Local tools and delegation enabled · MCP and project memory off';
    el('submit').disabled = sending || busy || !count || trials > config.max_trials || !form.checkValidity();
    el('submit').textContent = sending ? 'Starting…' : 'Run experiment';
  }

  function renderStatus(job) {
    const box = el('status');
    const results = el('results');
    const running = ['running','queued'].includes(job.state);
    busy = running || job.online === false;
    results.hidden = !(job.dataset === active && job.state === 'completed');
    if (!results.hidden) {
      results.href = '/datasets/' + encodeURIComponent(active) + '/compare?experimentId=' + encodeURIComponent(job.experiment);
    }
    box.hidden = false;
    if (job.online === false) box.textContent = 'AX launcher offline. Run bash evals/up.sh on the host.';
    else if (running) {
      watching = job.id;
      box.textContent = 'AX ' + job.state + ' · ' + job.variant + ' · ' +
        quantity(job.trials, 'trial') + '. You can close this window while AX works.';
    } else if (!results.hidden && watching && watching === job.id) {
      box.textContent = 'Experiment finished. Open Last results to view scores and traces.';
    } else if (job.dataset === active && job.state === 'failed') {
      box.textContent = 'Last run failed during ' + job.phase + '. Check ax_local/.local/phoenix-ax.log and reports/evals/ax-' + job.id + '/.';
    } else box.hidden = true;
    el('cancel').textContent = running ? 'Close' : 'Cancel';
    el('open').textContent = running ? 'AX running' : 'Run AX';
    update();
    clearTimeout(ticker);
    if (busy && active) ticker = setTimeout(poll, 3500);
  }

  async function poll() {
    try { renderStatus(await api(endpoint)); }
    catch (err) { busy = true; update(); showError(err); }
  }

  function option(id, label, value, preferred = false) {
    const node = doc.createElement('option');
    node.value = value;
    node.textContent = label;
    node.selected = preferred;
    el(id).append(node);
    return node;
  }

  function renderTask(row, index) {
    const task = doc.createElement('div');
    task.className = 'task row';
    task.innerHTML = `
      <label class="inline"><input type="checkbox">
        <span><span class="row"><strong></strong><span class="role"></span></span><small></small></span>
      </label>
      <button type="button" class="quiet" aria-expanded="false">${icon('down')}</button>
      <p hidden></p>`;
    const input = task.querySelector('input');
    const name = task.querySelector('strong');
    const details = task.querySelector('p');
    const expand = task.querySelector('button');
    const title = value => String(value).replaceAll('_',' ').replace(/^./, c => c.toUpperCase());
    name.textContent = row.name ? title(row.name) : 'Task ' + (index + 1);
    name.title = row.name || '';
    input.value = row.id;
    input.disabled = !row.valid;
    input.checked = row.valid && config.examples.length === 1;
    input.setAttribute('aria-label', name.textContent);
    task.querySelector('.role').textContent = title(row.role).replace(/^Qa /,'QA ');
    task.querySelector('small').textContent = row.valid ? row.task : 'Requires input.task and an allowed role';
    details.textContent = row.task;
    details.id = 'task-' + index;
    expand.hidden = !row.valid;
    expand.setAttribute('aria-controls', details.id);
    expand.setAttribute('aria-label', name.textContent + ' instructions');
    expand.onclick = () => {
      details.hidden = !details.hidden;
      expand.setAttribute('aria-expanded', String(!details.hidden));
      if (!details.hidden) task.scrollIntoView({block:'nearest'});
    };
    el('tasks').append(task);
  }

  function renderBindings(evaluators) {
    for (const [id, choices, preferred] of [['objective', evaluators.code, objective], ['evaluator', evaluators.llm, config.evaluator]]) {
      const current = el(id).value || preferred;
      el(id).replaceChildren();
      for (const e of choices) option(id, e.name, e.name, e.name === current).dataset.binding = e.id;
    }
    el('setup').hidden = !!(evaluators.llm.length && evaluators.code.length);
  }

  el('open').onclick = async () => {
    const dataset = active;
    config = null;
    watching = null;
    form.reset();
    el('columns').hidden = el('status').hidden = el('results').hidden = true;
    el('loading').hidden = false;
    el('dataset').textContent = 'Dataset';
    el('submit').disabled = true;
    for (const id of ['variant','judge','tasks','summary','runtime','error','evaluator','objective']) el(id).replaceChildren();
    el('manage').href = '/datasets/' + encodeURIComponent(dataset) + '/evaluators';
    host.toggleAttribute('dark', doc.documentElement.dataset.theme === 'dark' ||
      doc.defaultView.getComputedStyle(doc.body).colorScheme === 'dark');
    dialog.showModal();
    try {
      const [data, job, evaluators, info] = await Promise.all([
        api(endpoint + '/' + encodeURIComponent(dataset)), api(endpoint), datasetBindings(dataset),
        api('/v1/datasets/' + encodeURIComponent(dataset))]);
      if (dataset !== active || !dialog.open) return;
      config = data;
      el('dataset').textContent = info.data.name;
      data.examples.forEach(renderTask);
      el('tasks').hidden = !data.examples.length;
      el('empty').hidden = !!inputs().length;
      el('empty').textContent = 'Add examples with input.task and an optional input.role (' + data.roles.join(', ') + ').';
      for (const v of data.variants) option('variant', v.model + (v.parameters.reasoning_effort ? ' · ' + v.parameters.reasoning_effort : ''), v.name, v.name === 'qwen4-local');
      for (const judge of data.judges) option('judge', judge, judge, judge === data.judges[0]);
      renderBindings(evaluators);
      renderStatus(job);
      el('columns').hidden = false;
    } catch (err) { showError(err); }
    finally { el('loading').hidden = true; }
  };

  el('close').onclick = el('cancel').onclick = () => dialog.close();
  el('less').onclick = () => { el('repeat').stepDown(); update(); };
  el('more').onclick = () => { el('repeat').stepUp(); update(); };
  el('setup').onclick = async () => {
    const dataset = active;
    el('setup').disabled = true;
    el('error').textContent = '';
    try {
      for (const [id,type,name,field] of [['evaluator','llm',config.evaluator,'evidence'],['objective','code',objective,'facts']]) {
        if (el(id).options.length || active !== dataset) continue;
        const {data} = await api('/v1/evaluators?type=' + type + '&name=' + encodeURIComponent(name));
        if (data.length !== 1) throw new Error('Missing Phoenix definition ' + name);
        await api(bindingsPath(dataset), {name, evaluator_id:data[0].id,
          input_mapping:{literal_mapping:{}, path_mapping:{[field]:'$.output.' + field}}});
      }
      const bindings = await datasetBindings(dataset);
      if (active === dataset && dialog.open && config) {
        renderBindings(bindings);
        update();
      }
    } catch (err) { showError(err); }
    finally { el('setup').disabled = false; }
  };
  form.oninput = e => {
    if (e.target === el('toggle')) {
      for (const item of inputs()) item.checked = e.target.checked;
    }
    if (['variant','judge'].includes(e.target.id)) el('external').checked = false;
    update();
  };
  form.onsubmit = async event => {
    event.preventDefault();
    if (el('submit').disabled) return;
    sending = true;
    update();
    el('error').textContent = '';
    try {
      const job = await api(endpoint, {
        dataset: active, version: config.version, variant: el('variant').value, judge: el('judge').value,
        examples: selected(), repetitions: el('repeat').valueAsNumber, evaluator: el('evaluator').value,
        objective: el('objective').value, external: el('external').checked,
      });
      renderStatus(job);
    } catch (err) { showError(err); await poll(); }
    finally { sending = false; update(); }
  };

  // Phoenix navigates between datasets without a full page load.
  async function sync() {
    const next = datasetId(doc.location.pathname);
    if (active === next) return;
    active = next;
    clearTimeout(ticker);
    dialog.close();
    el('open').hidden = true;
    if (!active) return;
    try {
      const job = await api(endpoint);
      if (active !== next) return;
      el('open').hidden = false;
      renderStatus(job);
    } catch (err) {
      if (active !== next || [401,403].includes(err.status)) return;
      el('open').hidden = false;
      el('open').title = err.message;
    }
  }
  sync();
  setInterval(sync, 750);
}

if (globalThis.document) mount(globalThis.document);
