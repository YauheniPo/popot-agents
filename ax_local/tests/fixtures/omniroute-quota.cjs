// Disposable, network-isolated gateway fixture. Never loaded by production.
const originalFetch = globalThis.fetch;
let paidCalls = 0;
const routeReports = new Map();
const http = require('node:http');
const {EventEmitter} = require('node:events');
const request = http.request;
http.request = function (options, callback) {
  if (options.socketPath !== '/tmp/popot-route-fixture.sock' || options.path !== '/internal/model-route') {
    return request.apply(this, arguments);
  }
  const headers = new Headers(options.headers);
  const ticket = headers.get('X-Popot-Route-Ticket');
  const reports = routeReports.get(ticket) ?? [];
  reports.push([headers.get('X-Popot-Route-Index'), headers.get('X-Popot-Model'),
    headers.get('X-Popot-Route-Reason')]);
  routeReports.set(ticket, reports);
  const call = new EventEmitter();
  call.end = () => {
    const response = new EventEmitter();
    response.resume = () => {};
    callback(response);
    response.emit('end');
  };
  return call;
};
require('node:module').syncBuiltinESMExports();

globalThis.fetch = async function (input, init) {
  const url = new URL(typeof input === 'string' ? input : input.url ?? input.href);
  if (!['ollama.com', 'api.ollama.com', 'openrouter.ai', 'integrate.api.nvidia.com', 'platform.sophea.ai', 'host.docker.internal'].includes(url.hostname)) {
    return originalFetch(input, init);
  }
  const local = url.host === 'host.docker.internal:11434';
  const body = JSON.parse(init?.body ?? '{}');
  if (!url.pathname.endsWith('/chat/completions')) {
    return new Response(JSON.stringify(url.pathname.endsWith('/models') ? { data: url.hostname === 'platform.sophea.ai' ? [{id:'qwen4-max:free'}] : local ? [{id:'inkling-2-mini:latest'}] : [] } :
      { data: { limit: null, limit_remaining: 1000, usage: 0, is_free_tier: true }, models: [] }),
    { headers: { 'Content-Type': 'application/json' } });
  }
  const paid = ['ollama.com', 'api.ollama.com'].includes(url.hostname);
  if (new Headers(init?.headers).has('X-Popot-Route-Ticket')) {
    throw new Error('Internal routing capability reached an external provider');
  }
  if (paid) paidCalls += 1;
  const prompt = JSON.stringify(body.messages ?? []);
  if (prompt.includes('run-cooldown-primary-failure') && body.model === 'deepseek-v4.1-flash:1017') {
    return Response.json({error: 'temporary provider failure'}, {status: 503});
  }
  if ((paid && !prompt.includes('paid-available')) ||
      (url.hostname === 'platform.sophea.ai' && (prompt.includes('sophea-unavailable') || prompt.includes('local-unavailable') || prompt.includes('free-primary-unavailable'))) ||
      (local && (prompt.includes('local-unavailable') || prompt.includes('free-primary-unavailable'))) ||
      (url.hostname === 'integrate.api.nvidia.com' && prompt.includes('free-primary-unavailable'))) {
    return new Response(JSON.stringify({ error: 'you have reached your monthly usage limit' }), {
      status: 429, headers: { 'Content-Type': 'application/json' },
    });
  }
  return new Response(JSON.stringify({
    id: 'quota-fixture', object: 'chat.completion', created: 1, model: body.model,
    choices: [{ index: 0, message: { role: 'assistant', content: prompt.includes('live-route-probe') ?
      JSON.stringify(routeReports.get('t'.repeat(32)) ?? []) : prompt.includes('compression-canary') ?
      JSON.stringify({messages: body.messages, tools: body.tools}) : prompt.includes('run-cooldown-probe') ?
      body.model : prompt.includes('quota-repeat-probe') ?
      'OLLAMA_CALLS=' + paidCalls : paid ? 'PAID_OK' : local ? 'LOCAL_OK' :
      url.hostname === 'platform.sophea.ai' ? 'SOPHEA_OK' : url.hostname === 'integrate.api.nvidia.com' ? 'FREE_PRIMARY_OK' : 'FREE_SECONDARY_OK' }, finish_reason: 'stop' }],
    usage: { prompt_tokens: 1, completion_tokens: 1, total_tokens: 2 },
  }), { headers: { 'Content-Type': 'application/json' } });
};
