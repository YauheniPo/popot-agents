export const Fragment = Symbol.for('popot.ui.fragment');
let currentInstance = null;

function findElements(node, type, matches = []) {
  if (!node || typeof node !== 'object') return matches;
  if (Array.isArray(node)) {
    for (const child of node) findElements(child, type, matches);
    return matches;
  }
  const accepted = typeof type === 'string'
    ? node.type === type
    : typeof type === 'function'
      ? node.type?.name === type.name
      : node.type === type;
  if (accepted) matches.push(node);
  if (node.children) findElements(node.children, type, matches);
  return matches;
}

export function createElement(type, props, ...children) {
  return { type, props: props ?? {}, children, __popotElement: true };
}

function isProps(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value) && !value.__popotElement;
}

export function h(type, ...args) {
  if (args.length > 0 && isProps(args[0])) {
    return createElement(type, args[0], ...args.slice(1));
  }
  return createElement(type, null, ...args);
}

const TAG_HELPERS = {
  $a: 'a', $A: 'article', $b: 'br', $B: 'button', $c: 'code', $D: 'details',
  $d: 'div', $2: 'h2', $3: 'h3', $o: 'output', $p: 'p', $P: 'pre',
  $S: 'section', $n: 'span', $t: 'strong', $m: 'summary',
};
for (const [helper, tag] of Object.entries(TAG_HELPERS)) {
  globalThis[helper] = (...args) => h(tag, ...args);
}
globalThis.$ = (...children) => createElement(Fragment, null, ...children);
globalThis.$C = (component, props, ...children) => createElement(component, props, ...children);
globalThis.$g = (tag, ...args) => h(tag, ...args);
globalThis.__POPOT_UI_JSX__ = { h, createElement, Fragment };

export function useState(initial) {
  const instance = currentInstance;
  const index = instance.cursor++;
  if (!(index in instance.slots)) {
    instance.slots[index] = typeof initial === 'function' ? initial() : initial;
  }
  const setState = (value) => {
    instance.slots[index] = typeof value === 'function' ? value(instance.slots[index]) : value;
  };
  return [instance.slots[index], setState];
}

export function useEffect(effect) {
  const instance = currentInstance;
  instance.cursor++;
  instance.effects.push(effect);
}

export function mount(component, initialProps = {}) {
  const instance = { slots: [], cursor: 0, effects: [], cleanups: [], tree: null };
  const render = (props = initialProps) => {
    instance.cursor = 0;
    instance.effects = [];
    currentInstance = instance;
    try {
      instance.tree = component(props);
    } finally {
      currentInstance = null;
    }
    return instance.tree;
  };
  const view = {
    instance,
    render,
    get tree() { return instance.tree; },
    get effects() { return instance.effects; },
    runEffects() {
      for (const effect of instance.effects) {
        const cleanup = effect();
        if (typeof cleanup === 'function') instance.cleanups.push(cleanup);
      }
    },
    cleanup() {
      for (const cleanup of instance.cleanups.splice(0)) cleanup();
    },
    findAll(type) {
      return findElements(instance.tree, type);
    },
    find(type) {
      return findElements(instance.tree, type)[0] ?? null;
    },
  };
  render(initialProps);
  return view;
}

export function text(node) {
  if (node === null || node === undefined || typeof node === 'boolean') return '';
  if (typeof node === 'string' || typeof node === 'number') return String(node);
  if (Array.isArray(node)) return node.map(text).join('');
  return text(node.children);
}

export function findAll(node, type) {
  return findElements(node, type);
}

export function findByText(node, tag, pattern) {
  return findElements(node, tag).find((element) => pattern.test(text(element)));
}
