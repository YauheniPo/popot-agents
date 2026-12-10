// Run-scoped target cooldown for pinned OmniRoute 3.8.51 combo dispatch.
import {readFileSync, readdirSync, realpathSync} from 'node:fs';
import {request} from 'node:http';
import {registerHooks} from 'node:module';
import {pathToFileURL} from 'node:url';

function header(headers, name) {
  if (typeof headers?.get === 'function') return headers.get(name);
  return Object.entries(headers ?? {}).find(([key]) => key.toLowerCase() === name)?.[1];
}

export class RunCooldown {
  constructor(seconds, now = () => performance.now()) {
    if (!Number.isSafeInteger(seconds) || seconds <= 0) {
      throw new Error('OmniRoute routing.failedTargetCooldownSeconds must be a positive integer');
    }
    this.duration = seconds * 1000;
    this.now = now;
    this.failures = new Map();
  }

  blocked(key) {
    const until = this.failures.get(key) ?? 0;
    if (until > this.now()) return until;
    this.failures.delete(key);
    return 0;
  }

  wrap(options) {
    const run = header(options.requestHeaders, 'x-popot-run-id');
    const root = header(options.requestHeaders, 'x-popot-root-session-id');
    if (!/^[a-f0-9]{32}$/.test(run ?? '') || !/^[a-f0-9]{16}$/.test(root ?? '')) return options;
    for (const [key, until] of this.failures) {
      if (until <= this.now()) this.failures.delete(key);
    }
    const key = model => `${root}:${run}:${model}`;
    let retryAt = Infinity;
    let cooldownOnly = true;
    return {...options,
      isModelAvailable: (model, target) => {
        const until = this.blocked(key(model));
        if (until) {
          retryAt = Math.min(retryAt, until);
          return false;
        }
        cooldownOnly = false;
        if (options.isModelAvailable) return options.isModelAvailable(model, target);
        return true;
      },
      handleSingleModel: async (body, model, target) => {
        const until = this.blocked(key(model));
        if (until) {
          return Response.json({error: {message: 'Target is cooling down for this workflow run',
            code: 'RUN_TARGET_COOLDOWN'}}, {status: 429,
            headers: {'Retry-After': String(Math.max(1, Math.ceil((until - this.now()) / 1000)))}});
        }
        cooldownOnly = false;
        try {
          const response = await options.handleSingleModel(body, model, target);
          if (response.status >= 400 && !options.signal?.aborted) {
            this.failures.set(key(model), this.now() + this.duration);
          }
          return response;
        } catch (error) {
          if (!options.signal?.aborted) this.failures.set(key(model), this.now() + this.duration);
          throw error;
        }
      },
      finishRoute: response => {
        options.finishRoute?.(response);
        if (response.status === 503 && cooldownOnly && Number.isFinite(retryAt)
            && !options.signal?.aborted && !response.headers.has('Retry-After')) {
          response.headers.set('Retry-After', String(Math.max(1, Math.ceil((retryAt - this.now()) / 1000))));
        }
      }};
  }
}

function reportRoute(socketPath, headers) {
  return new Promise((resolve, reject) => {
    const call = request({socketPath, path: '/internal/model-route', method: 'POST',
      headers, signal: AbortSignal.timeout(1000)}, response => {
      response.resume();
      response.once('end', resolve);
      response.once('error', reject);
    });
    call.once('error', reject);
    call.end();
  }).catch(error => console.warn('AX model route notification failed', error.name));
}

function routeFailure(error) {
  switch (error?.name) {
    case 'TimeoutError': return 'timeout';
    case 'AbortError': return 'aborted';
    default: return 'upstream_error';
  }
}

function withTargetHeader(response, model) {
  try {
    response.headers.set('X-Popot-Model', model);
    return response;
  } catch (error) {
    // Fetch responses can have immutable headers. Preserve their body stream.
    if (!(error instanceof TypeError) || response.status < 200) throw error;
    const headers = new Headers(response.headers);
    headers.set('X-Popot-Model', model);
    return new Response(response.body, {status: response.status, statusText: response.statusText, headers});
  }
}

function compatibleTargetParameters(options) {
  return {...options, handleSingleModel: (body, model, target) => {
    if (model === 'sophea/qwen4-35b-a3b:free' && Object.hasOwn(body, 'reasoning_effort')) {
      // Copy the body so subsequent fallback targets keep their reasoning settings.
      body = {...body};
      delete body.reasoning_effort;
    }
    return options.handleSingleModel(body, model, target);
  }};
}

// Capture the leaf targets actually dispatched by this invocation. The native
// response headers sometimes use an internal provider ID instead of its public alias.
export function traceTargets(options, socketPath = process.env.POPOT_MODEL_ROUTE_SOCKET) {
  const sid = header(options.requestHeaders, 'x-popot-session-id');
  const root = header(options.requestHeaders, 'x-popot-root-session-id');
  if (![sid, root].some(id => /^[a-f0-9]{16}$/.test(id ?? ''))) return options;
  const attempts = [];
  let sequence = 0;
  let notification;
  const ticket = header(options.requestHeaders, 'x-popot-route-ticket');
  return {...options,
    handleSingleModel: async (body, model, target) => {
      if (!/^[A-Za-z0-9_.:-]+\/[A-Za-z0-9_./:-]+$/.test(model) || model.length > 300)
        return options.handleSingleModel(body, model, target);
      let attempt = attempts.at(-1);
      if (attempt?.model !== model) {
        const reason = attempt ? attempt.failure ?? 'unknown' : 'initial';
        attempt = {model, reason};
        if (attempts.length === 12) attempts.shift();
        attempts.push(attempt);
        sequence++;
        if (socketPath && /^[A-Za-z0-9_-]{32}$/.test(ticket ?? '')) {
          // Best effort. A missing observer must never delay, cancel or retry generation.
          const index = String(sequence);
          const notify = () => reportRoute(socketPath, {'X-Popot-Route-Ticket': ticket,
            'X-Popot-Route-Index': index, 'X-Popot-Model': model, 'X-Popot-Route-Reason': reason});
          notification = notification ? notification.then(notify) : notify();
        }
      }
      let response;
      try {
        response = await options.handleSingleModel(body, model, target);
        attempt.failure = response.status >= 400 ? 'http_' + response.status : undefined;
      } catch (error) {
        attempt.failure = routeFailure(error);
        throw error;
      }
      return withTargetHeader(response, model);
    },
    finishRoute: response => {
      if (attempts.length) {
        response.headers.set('X-Popot-Route', attempts.map(item => item.model).join(','));
        response.headers.set('X-Popot-Route-Reasons', attempts.map(item => item.reason).join(','));
        response.headers.set('X-Popot-Route-Index', String(sequence - attempts.length + 1));
      }
    }};
}

const entry = 'async function _(a){let b=a.combo?.traceInvocationId';
const wrapped = 'async function _(a){a=globalThis.__popotRunCooldown(a);let b=a.combo?.traceInvocationId';

export function patchComboRunCooldown(source) {
  if (source.includes(wrapped)) return source;
  const trace = 'd.headers.set("X-OmniRoute-Combo-Trace",';
  if (source.split(entry).length !== 2 || source.split(trace).length !== 2) {
    throw new Error('Unsupported OmniRoute combo entry; review the pinned-version patch');
  }
  return source.replace(entry, wrapped).replace(trace, 'a.finishRoute?.(d);' + trace);
}

export function installRunCooldown(seconds, root = '/app/.build/next/server/chunks') {
  const policy = new RunCooldown(seconds);
  const modules = new Set();
  for (const file of readdirSync(root).filter(name => name.endsWith('.js'))) {
    const path = root + '/' + file;
    const source = readFileSync(path, 'utf8');
    if (!source.includes(entry) && !source.includes(wrapped)) continue;
    patchComboRunCooldown(source);
    modules.add(pathToFileURL(realpathSync(path)).href);
  }
  if (!modules.size) throw new Error('Unsupported OmniRoute: combo dispatch module not found');
  globalThis.__popotRunCooldown = options => policy.wrap(traceTargets(compatibleTargetParameters(options)));
  return registerHooks({load(url, context, next) {
    const result = next(url, context);
    if (!modules.has(url)) return result;
    return {...result, source: patchComboRunCooldown(result.source == null ?
      readFileSync(new URL(url), 'utf8') : Buffer.from(result.source).toString('utf8'))};
  }});
}

export function installPinnedRunCooldown(root) {
  const version = JSON.parse(readFileSync(root + '/package.json', 'utf8')).version;
  if (version !== '3.8.51') throw new Error('Unsupported OmniRoute run cooldown version ' + version);
  const config = JSON.parse(readFileSync(root + '/popot-omniroute-settings.json', 'utf8'));
  return installRunCooldown(config.routing.failedTargetCooldownSeconds, root + '/.build/next/server/chunks');
}

if (process.env.POPOT_OMNIROUTE_RUN_COOLDOWN === '1') installPinnedRunCooldown('/app');
