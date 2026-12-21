import assert from 'node:assert/strict';
import test from 'node:test';
import { activeGraph } from '../memory/ui/knowledgeLabels.ts';

test('activeGraph ignores non-string chunk document ids when hiding archived nodes', () => {
  const graph = {
    nodes: [
      { id: 'doc', stage: 'document' },
      { id: 'string-chunk', stage: 'chunk', document_id: 'doc' },
      { id: 'object-chunk', stage: 'chunk', document_id: 42 },
    ],
    links: [],
  };
  const visible = activeGraph(graph, ['doc']);
  assert.deepEqual(visible.nodes.map(node => node.id), ['object-chunk']);
});

test('activeGraph ignores non-string summary source chunk ids when hiding archived nodes', () => {
  const graph = {
    nodes: [
      { id: 'doc', stage: 'document' },
      { id: 'numeric-summary', stage: 'summary', source_chunk_id: 42 },
      { id: 'hidden-summary', stage: 'summary', source_chunk_id: 'hidden-chunk' },
      { id: 'hidden-chunk', stage: 'chunk' },
    ],
    links: [],
  };
  const visible = activeGraph(graph, ['hidden-chunk']);
  assert.deepEqual(visible.nodes.map(node => node.id), ['doc', 'numeric-summary']);
});
