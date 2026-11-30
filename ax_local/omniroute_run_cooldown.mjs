// Run-scoped target cooldown for pinned OmniRoute 3.8.51 combo dispatch.
import {readFileSync, readdirSync, realpathSync} from 'node:fs';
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
    return {...options,
      isModelAvailable: (model, target) => {
        if (this.blocked(key(model))) return false;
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
      }};
  }
}

const entry = 'async function _(a){let b=a.combo?.traceInvocationId';
const wrapped = 'async function _(a){a=globalThis.__popotRunCooldown(a);let b=a.combo?.traceInvocationId';

export function patchComboRunCooldown(source) {
  if (source.includes(wrapped)) return source;
  if (source.split(entry).length !== 2 || !source.includes('X-OmniRoute-Combo-Trace')) {
    throw new Error('Unsupported OmniRoute combo entry; review the pinned-version patch');
  }
  return source.replace(entry, wrapped);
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
  globalThis.__popotRunCooldown = options => policy.wrap(options);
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
