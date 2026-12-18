import { readFileSync } from 'node:fs';
import { registerHooks, stripTypeScriptTypes } from 'node:module';
import { fileURLToPath } from 'node:url';
import { padTransformedLines, transformTsx } from './tsx_transform.mjs';
import * as react from './ui_react_stub.mjs';

const reactUrl = new URL('./ui_react_stub.mjs', import.meta.url).href;
const tenantUrl = new URL('./provider_tenant_stub.mjs', import.meta.url).href;
const uiDirectory = new URL('../../memory/ui/', import.meta.url).href;
const modalShellUrl = 'data:text/javascript,export default function ModalShell() { return null; }';
const readTextPrefixUrl = 'data:text/javascript,export default function readTextPrefix(...args) '
  + '{ return globalThis.__UI_TEST_STUBS__.readTextPrefix(...args); }';
const queryUrl = 'data:text/javascript,export function useQuery(options) '
  + '{ return globalThis.__UI_TEST_STUBS__.useQuery(options); }';
const graphUrl = 'data:text/javascript,export function requestGraph(...args) '
  + '{ return globalThis.__UI_TEST_STUBS__.requestGraph(...args); }';
const stylesUrl = 'data:text/javascript,export default { diagnostics: "diagnostics" };';
const relativeModules = new Set(['./sessionDiagnostics', './knowledgeLabels', './linkedKnowledge']);

export function registerUiHooks() {
  globalThis.__UI_TEST_STUBS__ ??= {};
  registerHooks({
    resolve(specifier, context, nextResolve) {
      if (specifier === 'react') return { url: reactUrl, shortCircuit: true };
      if (specifier === '@/modules/tenant/TenantProvider') return { url: tenantUrl, shortCircuit: true };
      if (specifier === '@/ui/elements/ModalShell') return { url: modalShellUrl, shortCircuit: true };
      if (specifier === '@/utils/readTextPrefix') return { url: readTextPrefixUrl, shortCircuit: true };
      if (specifier === '@tanstack/react-query') return { url: queryUrl, shortCircuit: true };
      if (specifier === './getBrainGraph' && context.parentURL?.startsWith(uiDirectory)) {
        return { url: graphUrl, shortCircuit: true };
      }
      if (specifier.endsWith('.css')) return { url: stylesUrl, shortCircuit: true };
      if (relativeModules.has(specifier) && context.parentURL?.startsWith(uiDirectory)) {
        return { url: new URL(`${specifier}.ts`, context.parentURL).href, shortCircuit: true };
      }
      return nextResolve(specifier, context);
    },
    load(url, context, nextLoad) {
      if (url.startsWith(uiDirectory) && url.endsWith('.tsx')) {
        const source = readFileSync(fileURLToPath(url), 'utf8');
        const stripped = stripTypeScriptTypes(transformTsx(source), { mode: 'strip' });
        return { format: 'module', source: padTransformedLines(source, stripped), shortCircuit: true };
      }
      if (url.startsWith(uiDirectory) && url.endsWith('.ts')) {
        const source = readFileSync(fileURLToPath(url), 'utf8');
        return { format: 'module', source: stripTypeScriptTypes(source, { mode: 'strip' }), shortCircuit: true };
      }
      return nextLoad(url, context);
    },
  });
}

export { react };
