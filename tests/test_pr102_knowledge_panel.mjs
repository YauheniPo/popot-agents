import assert from 'node:assert/strict';
import test from 'node:test';
import { registerUiHooks } from './helpers/ui_harness.mjs';
import { mount, text } from './helpers/ui_react_stub.mjs';

registerUiHooks();
const { default: KnowledgePanel } = await import(new URL('../memory/ui/KnowledgePanel.tsx', import.meta.url).href);

const instance = { instanceId: 'instance-1' };

// The test renderer is shallow. Render the selected panel with its actual props.
function mountPanel(props) {
  const { tree } = mount(KnowledgePanel, props);
  return mount(tree.type, tree.props);
}

function graphPayload() {
  return {
    nodes: [
      { id: 'entity-1', stage: 'entity' },
      { id: 'doc-1', stage: 'document', name: 'source.md' },
      { id: 'chunk-1', stage: 'chunk', document_id: 'doc-1', text: '{"ok":true}', t_created: 1700000000000,
        external_metadata: { popot_memory: { record: { references: ['https://example.com/a'] , recorded_at: '2026-01-02' } } } },
      { id: 'chunk-2', stage: 'chunk', text: 'plain text',
        external_metadata: { popot_memory: { record: { references: ['not-a-url'] } } } },
      { id: 'chunk-3', stage: 'chunk', text: '' },
      { id: 'summary-1', stage: 'summary', source_chunk_id: 'chunk-2', text: 'summary text' },
    ],
    links: [
      { source: 'entity-1', target: 'chunk-1' },
      { source: 'entity-1', target: 'chunk-2' },
      { source: 'entity-1', target: 'chunk-3' },
      { source: 'chunk-2', target: 'summary-1' },
    ],
  };
}

test('KnowledgePanel shows empty graph and disabled detail query', () => {
  let options;
  globalThis.__UI_TEST_STUBS__.useQuery = (value) => {
    options = value;
    return { data: null, isFetching: false, isError: false, refetch: () => {} };
  };
  const graph = { nodes: [], links: [] };
  const view = mountPanel({ instance, datasetId: 'ds', entityId: 'entity-1', graph });
  assert.equal(options.enabled, false);
  assert.equal(options.staleTime, 30000);
  assert.equal(options.retry, false);
  assert.match(text(view.tree), /Saved knowledge · 0/);
  assert.match(text(view.tree), /No linked text fragments/);
});

test('KnowledgePanel renders linked records, loading, error and hydrated details', async () => {
  const graph = graphPayload();
  const detailsPayload = {
    nodes: [
      { ...graph.nodes[4], text: '{"hydrated":true}', external_metadata: { popot_memory: {
        record: { references: ['https://example.com/c'], recorded_at: '2026-01-03' },
      } } },
    ],
    links: [],
  };
  let options;
  let queryState = { data: null, isFetching: true, isError: false, refetch: () => {} };
  let refetched = 0;
  globalThis.__UI_TEST_STUBS__.useQuery = (value) => {
    options = value;
    return queryState;
  };
  const requests = [];
  globalThis.__UI_TEST_STUBS__.requestGraph = async (...args) => {
    requests.push(args);
    return { json: async () => detailsPayload };
  };
  const view = mountPanel({ instance, datasetId: 'ds', entityId: 'entity-1', graph });
  assert.equal(options.enabled, true);
  assert.match(text(view.tree), /Loading source text/);
  assert.match(text(view.tree), /source\.md/);
  assert.match(text(view.tree), /Recorded: 2026-01-02/);
  assert.match(text(view.tree), /Extracted summaries · 1/);
  assert.match(text(view.tree), /summary text/);

  const signal = new AbortController().signal;
  const loaded = await options.queryFn({ signal });
  assert.equal(requests.length, 1);
  assert.equal(requests[0][0], instance);
  assert.equal(requests[0][1], 'ds');
  assert.equal(requests[0][2], 'application/json');
  assert.equal(requests[0][3], signal);
  assert.equal(loaded.nodes[0].id, 'chunk-3');
  assert.equal(loaded.nodes[0].text, '{"hydrated":true}');

  queryState = { data: detailsPayload, isFetching: false, isError: false, refetch: () => {} };
  view.render();
  assert.match(text(view.tree), /hydrated/);
  assert.doesNotMatch(text(view.tree), /Loading source text/);

  queryState = { data: null, isFetching: false, isError: false, refetch: () => {} };
  view.render();
  assert.match(text(view.tree), /Text is unavailable in the loaded graph/);

  queryState = { data: null, isFetching: false, isError: true, refetch: () => { refetched++; } };
  view.render();
  assert.match(text(view.tree), /Could not load source text/);
  const retry = view.findAll('button').find((button) => text(button) === 'Retry');
  retry.props.onClick();
  assert.equal(refetched, 1);
});

test('KnowledgePanel shows ingested timestamps and safely renders non-link sources', () => {
  const graph = {
    nodes: [
      { id: 'entity-1', stage: 'entity' },
      { id: 'chunk-2', stage: 'chunk', text: 'plain',
        external_metadata: { popot_memory: { record: { pr: 'https://example.com/pr' } } } },
      { id: 'chunk-4', stage: 'chunk', text: 'more',
        external_metadata: { popot_memory: { record: { references: ['not-a-url'] } } } },
      { id: 'chunk-5', stage: 'chunk', text: 'created', t_created: 1700000000000 },
    ],
    links: [{ source: 'entity-1', target: 'chunk-2' }, { source: 'entity-1', target: 'chunk-4' },
      { source: 'entity-1', target: 'chunk-5' }],
  };
  globalThis.__UI_TEST_STUBS__.useQuery = () => ({ data: null, isFetching: false, isError: false, refetch: () => {} });
  const view = mountPanel({ instance, datasetId: 'ds', entityId: 'entity-1', graph });
  assert.match(text(view.tree), /Source document/);
  assert.match(text(view.tree), /Source:/);
  assert.match(text(view.tree), /not-a-url/);
  assert.match(text(view.tree), /Ingested:/);
});

test('KnowledgePanel fetches the selected file and renders its static dependencies', async () => {
  const graph = { nodes: [{ id: 'file', type: 'CodeFileReference' }], links: [] };
  const details = {
    path: 'src/queue.py', purpose: 'Schedule work.', indexed_at: 1700000000,
    symbols: ['queue.run · src/queue.py:4'], imports: ['asyncio'],
    outgoing: ['calls worker.run · src/worker.py:6'], incoming: ['calls from cli.main · src/cli.py:11'],
    totals: { symbols: 4, imports: 1, incoming: 1, outgoing: 1 },
  };
  let options;
  let state = {};
  globalThis.__UI_TEST_STUBS__.useQuery = query => {
    options = query;
    return state;
  };
  const signal = new AbortController().signal;
  const client = {
    ...instance,
    fetch: async (url, init) => {
      assert.equal(url, '/v1/popot/code-graph?dataset_id=ds&node_id=file');
      assert.equal(init.signal, signal);
      return { ok: true, json: async () => details };
    },
  };
  const view = mountPanel({ instance: client, datasetId: 'ds', entityId: 'file', graph });
  assert.match(text(view.tree), /Reading code graph/);
  assert.deepEqual(options.queryKey, ['code-details', instance.instanceId, 'ds', 'file']);
  state = { data: await options.queryFn({ signal }) };
  view.render();
  const rendered = text(view.tree);
  for (const value of ['Schedule work.', 'Definitions · 4', 'asyncio', 'worker.run', 'cli.main', 'Showing the first 1']) {
    assert.ok(rendered.includes(value), value);
  }
  assert.doesNotMatch(rendered, /Saved knowledge/);
  state = { data: { ...details, purpose: null } };
  view.render();
  assert.match(text(view.tree), /Defines queue.run/);
  state = { data: { ...details, symbols: [], purpose: null, indexed_at: null, totals: { ...details.totals, symbols: 0 } } };
  view.render();
  assert.match(text(view.tree), /No module description available/);
  assert.ok(view.findAll('p').some(p => text(p) === 'Static analysis'));
  state = { data: { matches: [] } };
  view.render();
  assert.match(text(view.tree), /No source file/);
  client.fetch = async () => ({ ok: false });
  await assert.rejects(options.queryFn({ signal }), /Cannot load dependencies/);
  let retried = false;
  state = { isError: true, refetch: () => { retried = true; } };
  view.render();
  view.findAll('button')[0].props.onClick();
  assert.equal(retried, true);
});
