import assert from 'node:assert/strict';
import { activeGraph, canvasLayers, knowledgeLabels } from '../memory/ui/knowledgeLabels.ts';
import { linkedKnowledge, safeSourceUrl } from '../memory/ui/linkedKnowledge.ts';

const record = { recorded_at: '2026-10-10', agent_model: 'example',
  references: ['https://github.com/a/b/pull/70'], memories: [{ text: 'Retry waits 60 seconds.' }] };
const metadata = JSON.stringify({ popot_memory: { version: 2, title: 'PR #70 retry policy', record } });
const raw = { nodes: [
  { id: 'e', stage: 'entity', name: 'HTTP retries' },
  { id: 'd', stage: 'document', name: 'memory_deadbeef', external_metadata: metadata },
  { id: 'c', stage: 'chunk', document_id: 'd', text: 'Retry waits 60 seconds.', external_metadata: metadata },
  { id: 's', stage: 'summary', source_chunk_id: 'c', text: 'Retries' },
], links: [{ source: 'c', target: 'e' }, { source: 'c', target: 'd' }, { source: 's', target: 'c' }] };
assert.deepEqual(activeGraph(raw, ['d']).nodes.map(node => node.id), ['e']);
const graph = knowledgeLabels(raw);
assert.equal(graph.nodes[1].name, 'PR #70 retry policy');
assert.equal(graph.nodes[2].name, 'Fragment · PR #70 retry policy');
assert.equal(graph.nodes[3].name, 'Summary · PR #70 retry policy');
assert.equal(graph.nodes[0].name, 'HTTP retries');
assert.equal(raw.nodes[1].name, 'memory_deadbeef', 'must not mutate React Query cache');
assert.deepEqual(graph.links, raw.links, 'preserve graph identities and edges');
const knowledge = linkedKnowledge('e', graph)[0];
assert.equal(knowledge.recordedAt, '2026-10-10');
assert.equal(knowledge.sourceUri, 'https://github.com/a/b/pull/70');
assert.deepEqual(knowledge.provenance, record);
assert.equal(safeSourceUrl('https://github.com/a/b/pull/70,'), 'https://github.com/a/b/pull/70');
const legacy = { nodes: [{ id: 'd', stage: 'document', name: 'README.md' }], links: [] };
assert.equal(knowledgeLabels(legacy).nodes[0].name, 'README.md');
console.log('Knowledge labels and provenance checks passed');

const all = { governance: { nodes: [{ id: 'foreign' }] }, content: graph };
assert.deepEqual(canvasLayers(all, 'selected'), [graph]);
assert.deepEqual(canvasLayers({ governance: all.governance, content: null }, 'selected'), []);
assert.deepEqual(canvasLayers({ governance: all.governance, content: null }, null), [all.governance]);
assert.equal(graph.nodes[1].source_node_set, 'ax_memory');
assert.equal(graph.nodes[2].source_node_set, 'ax_memory');
assert.equal(graph.nodes[3].source_node_set, 'ax_memory');
const tagged = knowledgeLabels({ nodes: [
  { id: '1', stage: 'entity', entity_type: 'software' },
  { id: '2', stage: 'entity', source_node_set: 'native' },
  { id: '3', stage: 'chunk', belongs_to_set: ['existing'] },
  { id: '4', stage: 'context', type: 'GlobalContextSummary' },
  { id: '5' },
] });
assert.equal(tagged.nodes[0].source_node_set, 'type:software');
assert.equal(tagged.nodes[1].source_node_set, 'native');
assert.equal(tagged.nodes[2].source_node_set, undefined);
assert.equal(tagged.nodes[3].source_node_set, 'type:GlobalContextSummary');
assert.equal(tagged.nodes[4].source_node_set, undefined);

const sample = { nodes: ['old', 'new', 'shared', 'exclusive', 'frag', 'active', 'sum', 'ctx'].map(id => ({ id })),
  links: [
    ['sum', 'frag', 'made_from'], ['frag', 'exclusive', 'contains'], ['ctx', 'old', 'summarizes'],
    ['frag', 'shared', 'contains'], ['active', 'shared', 'contains'],
    ['frag', 'old', 'is_part_of'], ['active', 'new', 'is_part_of'],
  ].map(([source, target, relation]) => ({ source, target, relation })) };
const visible = activeGraph(sample, ['old']);
assert.deepEqual(visible.nodes.map(n => n.id), ['new', 'shared', 'active']);
assert.equal(visible.links.length, 2);
assert.equal(sample.nodes.length, 8);
assert.equal(activeGraph(sample, []), sample);

const sets = {
  nodes: [...sample.nodes, ...['unused', 'common', 'independent'].map(id => ({ id, type: 'NodeSet' }))],
  links: [...sample.links,
    {source: 'exclusive', target: 'unused', relation: 'belongs_to_set'},
    {source: 'frag', target: 'common', relation: 'belongs_to_set'},
    {source: 'active', target: 'common', relation: 'belongs_to_set'}],
};
assert.deepEqual(activeGraph(sets, ['old']).nodes.map(n => n.id),
  ['new', 'shared', 'active', 'common', 'independent']);

const mixed = { nodes: [
  { id: 'm', type: 'Entity' }, { id: 'f', type: 'CodeFileReference' },
  { id: 's', type: 'CodeSymbol' }, { id: 'd', type: 'ExternalDependency' }, { id: 'flow', type: 'CodeFlow' },
], links: [{ source: 'm', target: 's' }, { source: 'f', target: 's' }, { source: 's', target: 'd' }] };
const { codeNode, graphView } = await import('../memory/ui/knowledgeLabels.ts');
assert.equal(codeNode({ id: 'm', type: ['CodeSymbol'] }), false);
assert.deepEqual(graphView(mixed, 'Knowledge').nodes.map(n => n.id), ['m']);
assert.deepEqual(graphView(mixed, 'Knowledge').links, []);
assert.deepEqual(graphView(mixed, 'Code').nodes.map(n => n.id), ['f', 's', 'flow']);
assert.deepEqual(graphView(mixed, 'Code').links, [mixed.links[1]]);
assert.equal(graphView(mixed, 'All'), mixed);
assert.equal(mixed.nodes.length, 5);

const files = { nodes: [
  { id: 'a', type: 'CodeFileReference', file_path: 'a.py' },
  { id: 'b', type: 'CodeFileReference', file_path: 'b.py' },
  { id: 'method', type: 'CodeSymbol', file_path: 'a.py' },
], links: [{ source: 'a', target: 'method' }, { source: 'method', target: 'b', relation: 'calls' },
  { source: 'a', target: 'b', relation: 'calls' }] };
assert.deepEqual(graphView(files, 'Code').links, [{ source: 'a', target: 'b', relation: 'calls' }]);
assert.equal(graphView(files, 'Knowledge').nodes.length, 2);
assert.equal(graphView(files, 'All').links.length, 3);
