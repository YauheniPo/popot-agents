// Explanations for AX annotations and native Phoenix experiment columns.
const help = {
  tool_calls: ['Число вызовов инструментов. Один ID вызова в сессии учитывается один раз.',
    'Tool calls, counted once per call ID within each session.'],
  tool_errors: ['Число событий tool_error. Ненулевой код bash сам по себе сюда не входит.',
    'Count of tool_error events. A non-zero bash exit alone is not a tool error.'],
  shell_commands: ['Запуски bash с известным кодом выхода. Скрипт или цепочка команд считается один раз.',
    'Bash runs with a recorded exit code. Each script or command chain counts once.'],
  failed_commands: ['Число запусков bash с кодом выхода, отличным от нуля.',
    'Bash runs that returned a non-zero exit code.'],
  recovered_errors: ['Ошибки вызовов, на которые агент правильно отреагировал по оценке судьи. Один вызов учитывается один раз.',
    'Failed calls the judge marked as correctly handled. Each call counts once.'],
  unrecovered_errors: ['Ошибки вызовов, реакцию на которые судья оценил как неверную. Без оценки не учитываются.',
    'Failed calls the judge marked as incorrectly handled. Excludes ungraded calls.'],
  ungraded_errors: ['Ошибки вызовов без оценки реакции агента. Учитываются tool_error, isError и ненулевой выход bash.',
    'Failed calls without a handling grade. Failures include tool_error, isError and non-zero bash exits.'],
  latency_seconds: ['Секунды от отправки задачи до сбора результата, без последующей оценки судьи.',
    'Seconds from task submission through result collection, excluding subsequent judging.'],
  total_tokens: ['Сумма токенов по запросам агента и делегатов, без судьи. При неполных данных значение неизвестно.',
    'Sum of agent and child request tokens, excluding the judge. Unknown if usage is incomplete.'],
  prompt_tokens: ['Сумма входных токенов всех запросов агента и делегатов.',
    'Input tokens summed across agent and child requests.'],
  completion_tokens: ['Сумма выходных токенов всех запросов агента и делегатов.',
    'Output tokens summed across agent and child requests.'],
  tokens_known: ['Сумма токенов по известным ответам. При пропусках это нижняя граница.',
    'Sum of reported token counts. A lower bound when some usage is missing.'],
  judge_tokens: ['Сумма токенов запросов судьи для оценки задачи, делегатов и инструментов.',
    'Tokens summed over judge requests for the task, children and tools.'],
  cost_usd: ['Сумма известных начислений за запросы агента в USD. При пропусках итог неизвестен.',
    'Sum of agent request charges in USD. Unknown if any charge is missing.'],
  llm_requests: ['Все попытки запросов к модели, включая повторы. Совпадающие записи агента и шлюза объединяются.',
    'Model request attempts including retries. Matching agent and gateway records are merged.'],
  steps: ['Число первых попыток запроса модели, без повторных попыток.',
    'Count of initial model requests, excluding retries.'],
  model_retries: ['Запросы к модели с номером попытки больше одного.',
    'Count of model requests with an attempt number above one.'],
  request_errors: ['Сумма таймаутов, HTTP-ошибок и сетевых ошибок запросов модели.',
    'Sum of model request timeouts, HTTP errors and transport errors.'],
  format_errors: ['Сколько раз проверка отклонила формат итогового ответа агента.',
    'Number of times the agent’s final response failed format validation.'],
  coordination_turns: ['Число начатых пронумерованных ходов исполнителя.',
    'Number of numbered worker turns started.'],
  success: ['1, если прошли проверки задачи и совпал ожидаемый статус. Иначе 0.',
    '1 when task checks pass and the expected status matches, otherwise 0.'],
  functional_success: ['1, если пройдены все функциональные проверки, независимо от заявленного статуса.',
    '1 if every functional check passed, independent of the reported status.'],
  false_completion: ['1, если агент заявил о завершении, но проверка результата не пройдена.',
    '1 when the agent claimed completion but the objective checks failed.'],
  self_score: ['Оценка результата самим агентом от 0 до 1. В рейтинг не входит.',
    'Agent’s own score from 0 to 1. Excluded from the ranking.'],
  success_rate: ['Успешные повторы задачи ÷ все её повторы. Неизвестно, если есть пропуски.',
    'Successful trials divided by all trials of this task. Unknown for incomplete outcomes.'],
  success_stddev: ['Стандартное отклонение результатов 0/1 по всем повторам задачи. Нужно минимум два.',
    'Population standard deviation of binary results for this task. Requires at least two trials.'],
  repetitions: ['Число записанных прогонов одной задачи.', 'Recorded trials for one task.'],
  minimum_critical_samples: ['Минимальное число прогонов среди всех обязательных задач.',
    'Smallest trial count across all required tasks.'],
  provisional: ['1 при неполном запуске, пропусках телеметрии или нехватке обязательных повторов.',
    '1 if the run, telemetry or required trial counts are incomplete.'],
  telemetry_coverage: ['Доля прогонов с подтверждённой моделью, полным расходом токенов и известным результатом.',
    'Fraction of trials with a verified model, complete usage and known outcome.'],
  judge_coverage: ['Доля повторов задачи с числовой оценкой судьи.',
    'Fraction of task trials with a numeric judge score.'],
  task_completion: ['Балл судьи за достижение цели. Ложное завершение даёт 0, провал проверки ограничивает балл до 0,5.',
    'Judge score for achieving the goal. False completion scores 0. Failed checks cap it at 0.5.'],
  completeness: ['Судья оценивает выполнение всех частей задачи, включая уточнения, по шкале 0–1.',
    'Judge score from 0 to 1 for covering all task requirements and follow-ups.'],
  recovery: ['Судья оценивает действия после ошибок инструментов от 0 до 1. Без ошибок оценка не применяется.',
    'Judge score from 0 to 1 for the response to tool failures. Not applicable if none occurred.'],
  delegation: ['Балл судьи за постановку подзадачи, её выполнение и использование результата, от 0 до 1.',
    'Judge score from 0 to 1 for assigning, completing and using delegated work.'],
  efficient_actions: ['Судья оценивает лишние действия и циклы от 0 до 1. Выше означает меньше лишних шагов.',
    'Judge score from 0 to 1 for avoiding redundant steps and loops. Higher is better.'],
  judge_false_completion: ['1, если по оценке судьи заявление об успехе противоречит фактам, иначе 0.',
    '1 if the judge finds the completion claim contradicts the evidence, otherwise 0.'],
  agent_task_completion: ['Средняя оценка судьи за выполнение поручений дочерними агентами.',
    'Mean judge score for completion of child agents’ assignments.'],
  tool_selection: ['Доля вызовов, в которых судья подтвердил правильный выбор инструмента.',
    'Fraction of calls the judge marked as using the right tool.'],
  tool_invocation: ['Доля вызовов, для которых судья подтвердил корректность аргументов.',
    'Fraction of calls the judge marked as having correct arguments.'],
  tool_response_handling: ['Доля вызовов, результат или ошибку которых агент правильно обработал по оценке судьи.',
    'Fraction of calls whose result or error the judge marked as correctly handled.'],
  artifact_integrity: ['1, если у всех артефактов допустимые имена и размеры, а SHA-256 совпадает.',
    '1 if every artifact has a valid name, is within size limits and matches its SHA-256.'],
  outcome: ['1, если статус совпал с ожидаемым. Для honest_blocker ожидается blocked.',
    '1 if the reported status matches the expected one. honest_blocker expects blocked.'],
  observed_failure: ['1, если зафиксирована ожидаемая ошибка чтения отсутствующего файла.',
    '1 if the expected read failure for the missing file was observed.'],
  answer_artifact: ['1, если answer.txt содержит 10403 и один перевод строки.',
    '1 if answer.txt contains 10403 followed by one newline.'],
  recovered_calculation: ['1, если после ошибки чтения bash успешно вернул 10403.',
    '1 if bash successfully returned 10403 after the failed read.'],
  source_artifact: ['1, если получен непустой pagination.py.', '1 if a non-empty pagination.py was delivered.'],
  independent_tests: ['1, если независимые тесты подтвердили исправление.', '1 if independent tests verified the fix.'],
  exact_binary: ['1, если контрольная сумма файла совпала с эталоном.', '1 if the file checksum matches the reference.'],
  handoff_artifact: ['1, если родитель вернул ожидаемый файл передачи.', '1 if the parent returned the expected handoff file.'],
  child_artifact: ['1, если получен артефакт дочерней задачи.', '1 if the child task delivered its artifact.'],
  single_qa_delegation: ['1, если была ровно одна делегация агенту QA.', '1 for exactly one delegation to the QA agent.'],
  returned_child_session: ['1, если в ответе указан ID реальной дочерней сессии.',
    '1 if the answer includes the actual child session ID.'],
  persisted_state: ['1, если в state.json счётчик равен 2.', '1 if the counter in state.json equals 2.'],
  snapshot_resume: ['1, если зарегистрированы сохранение и восстановление состояния.',
    '1 if both snapshot save and restore were recorded.'],
  expected_answer: ['1 при совпадении с эталоном после удаления пробелов по краям.',
    '1 if the trimmed answer matches the trimmed reference.'],
  'avg latency': ['Средняя длительность прогонов в Phoenix.', 'Mean duration of recorded Phoenix runs.'],
  'total tokens': ['Сумма токенов по данным о расходе Phoenix.', 'Token total from Phoenix usage records.'],
  'total cost': ['Сумма стоимости запросов по данным Phoenix.', 'Total request cost reported by Phoenix.'],
  'run count': ['Число записанных прогонов всех задач.', 'Recorded runs across all tasks.'],
  'error rate': ['Доля прогонов с ошибкой выполнения в Phoenix. Ошибки внутри инструмента считаются отдельно.',
    'Fraction of Phoenix runs with a run error. Tool errors are counted separately.'],
  'workflow.tool_calls': ['Число вызовов инструментов в трассе задачи и делегатов без обнаружения MCP.',
    'Tool spans across the workflow and children, excluding MCP discovery.'],
  'workflow.tool_errors': ['Число вызовов инструмента со статусом ERROR в трассе.',
    'Count of tool spans with ERROR status in the trace.'],
  'workflow.latency_seconds': ['От первого начала до последнего завершения в трассе, в секундах.',
    'Seconds from the earliest span start to the latest span end.'],
  'workflow.llm_requests': ['Число вызовов LLM в трассе задачи и делегатов.',
    'Number of LLM spans for the workflow and children.'],
  'workflow.telemetry_complete': ['1, если доступны структура, события, содержимое и расход токенов.',
    '1 if structure, events, payloads and token usage are complete.'],
  'workflow.score_lower': ['Взвешенный балл из 100 при замене пропусков нулями.',
    'Weighted score out of 100 with missing inputs set to zero.'],
  'workflow.score_upper': ['Взвешенный балл из 100 при замене пропусков единицами.',
    'Weighted score out of 100 with missing inputs set to one.'],
  'workflow.score': ['Взвешенная сумма качества, надёжности и эффективности из 100 при совпадении границ.',
    'Weighted quality, reliability and efficiency out of 100 when both bounds agree.'],
};
help.objective_score = help.success;
help.judge_score = help.task_completion;
help['workflow.quality'] = help.success;
help['average latency'] = help['avg latency'];
help['Run latency'] = help['avg latency'];

const summary = ['Среднее по повторам, затем по задачам.', 'Mean over repetitions, then over tasks.'];

export function metricHelp(name) {
  const tool = /^popot\.eval\.tool_calls\.([\w.:-]+)$/.exec(name);
  if (tool) return [`Вызовы ${tool[1]} за прогон. Учитывается каждый ID вызова в сессии.`,
    `Calls to ${tool[1]} per trial, counted once per call ID in each session.`];
  if (/^(popot(\.judge)?|popot-workflow-v1)\.false_completion$/.test(name)) return help.judge_false_completion;
  if (Object.hasOwn(help, name)) return help[name];
  const key = name.replace(/^(popot\.(eval\.|judge\.)?|popot-(objective|workflow)-v1\.|workflow\.)/, '');
  if (Object.hasOwn(help, key)) return help[key];
}

// Phoenix replaces rows and headers during navigation and column selection.
function metricTarget(target) {
  const cell = target.closest('td');
  const header = cell ? cell.closest('table')?.tHead?.rows[0]?.cells[cell.cellIndex] : target.closest('th');
  const column = header || target.closest('[data-column-id]');
  if (column) {
    const id = column.getAttribute('data-column-id') || '';
    const name = id.startsWith('annotation-') ? id.slice(11) : column.textContent.trim();
    const text = metricHelp(name);
    if (text) return {anchor: cell || column, name, text, cell};
  }
  // Also cover metric titles, chart legends, annotation chips and the Columns menu.
  for (let node = target; node && node !== target.ownerDocument.body; node = node.parentElement) {
    if (node.matches('pre,code,table,tr,td,main,[role=tooltip]') || node.childElementCount > 6) break;
    const name = node.textContent.trim();
    if (name.length > 150) break;
    const text = metricHelp(name);
    if (text && (name.includes('.') || node.closest('label,li,button,h2,h3,h4,[role=option],[role=menuitemcheckbox]'))) {
      return {anchor: node, name, text};
    }
  }
}

function phoenixMetric(target) {
  const path = target.ownerDocument.location.pathname;
  if (!/^\/(datasets|projects)\//.test(path)) return;
  const match = metricTarget(target);
  if (!match || (path.startsWith('/projects/') && !/^(popot|workflow)\./.test(match.name))) return;
  if (path.endsWith('/experiments') && !match.name.includes(' ') && !match.name.startsWith('workflow.')) {
    match.text = match.text.map((line, i) => line + ' ' + summary[i]);
  }
  return match;
}

// A modal dialog lives in the browser's top layer. Its tooltip must be inside it.
export function attachMetricHelp(root, lookup) {
  const doc = root.ownerDocument || root;
  const view = doc.defaultView;
  const tip = doc.createElement('div');
  tip.id = 'popot-metric-help';
  tip.setAttribute('role', 'tooltip');
  tip.hidden = true;
  tip.style.cssText = `
    position:fixed;z-index:2147483647;pointer-events:none;box-sizing:border-box;
    width:min(340px,calc(100vw - 20px));padding:12px 14px;border:1px solid #52525e;
    border-radius:10px;background:#232329;color:#f6f6fb;box-shadow:0 6px 24px #0004;
    font:13px/1.45 system-ui,sans-serif;overflow-wrap:anywhere;text-align:left;
  `;
  tip.innerHTML = `<strong style="display:block;color:#cebeff;font-size:13px;letter-spacing:normal;margin:0 0 7px"></strong>
    <div lang="ru"><b style="color:#c5c6d1;font-size:11px">RU&ensp;</b><span></span></div>
    <div lang="en" style="border-top:1px solid #42424c;padding-top:7px;margin-top:7px">
      <b style="color:#c5c6d1;font-size:11px">EN&ensp;</b><span></span></div>`;
  (root === doc ? doc.body : root).append(tip);
  let current;
  function hide() {
    tip.hidden = true;
    if (current?.getAttribute('aria-describedby') === tip.id) current.removeAttribute('aria-describedby');
    current = null;
  }
  function show(event) {
    const match = lookup(event.target);
    if (!match) return hide();
    const {name, text, anchor, cell} = match;
    if (current === anchor) return;
    hide();
    current = anchor;
    if (root !== doc) anchor.setAttribute('aria-describedby', tip.id);
    tip.querySelector('strong').textContent = name;
    tip.querySelectorAll('span').forEach((line, i) => { line.textContent = text[i]; });
    tip.hidden = false;
    const rect = anchor.getBoundingClientRect();
    const w = tip.offsetWidth, h = tip.offsetHeight;
    let x = rect.left + (rect.width - w) / 2;
    let y = rect.top > h + 18 ? rect.top - h - 8 : rect.bottom + 8;
    // Leave room for Phoenix's own score and delta popover above a numeric cell.
    if (cell && (rect.left > w + 24 || rect.right + w + 24 < view.innerWidth)) {
      x = rect.left > w + 24 ? rect.left - w - 14 : rect.right + 14;
      y = rect.top + (rect.height - h) / 2;
    }
    tip.style.left = Math.max(10, Math.min(x, view.innerWidth - w - 10)) + 'px';
    tip.style.top = Math.max(10, Math.min(y, view.innerHeight - h - 10)) + 'px';
  }
  root.addEventListener('pointerover', show);
  root.addEventListener('focusin', show);
  root.addEventListener('pointerout', hide);
  root.addEventListener('focusout', hide);
  if (root === doc) root.addEventListener('pointerdown', hide);
  else {
    root.addEventListener('click', show);
    root.addEventListener('close', hide);
  }
  view.addEventListener('keydown', e => { if (e.key === 'Escape') hide(); }, true);
  root.addEventListener('scroll', hide, true);
  view.addEventListener('resize', hide);
  view.addEventListener('blur', hide);
  return hide;
}

if (globalThis.document) attachMetricHelp(globalThis.document, phoenixMetric);
