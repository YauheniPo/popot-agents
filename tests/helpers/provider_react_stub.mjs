export const Fragment = Symbol.for('popot.providerDiagnostics.fragment');

export const runtime = {
  states: [],
  cursor: 0,
  effects: [],
  reset() {
    this.states = [];
    this.cursor = 0;
    this.effects = [];
  },
  beginRender() {
    this.cursor = 0;
    this.effects = [];
  },
};

export function createElement(type, props, ...children) {
  return { type, props: props ?? {}, children };
}

export function useState(initial) {
  const index = runtime.cursor++;
  if (!(index in runtime.states)) runtime.states[index] = initial;
  const set = (value) => {
    runtime.states[index] = typeof value === 'function' ? value(runtime.states[index]) : value;
  };
  return [runtime.states[index], set];
}

export function useEffect(effect) {
  runtime.cursor++;
  runtime.effects.push(effect);
}
