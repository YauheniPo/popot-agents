// Presentation only: preserve graph IDs, edges and the query cache objects.
interface Node { id: string; stage?: string; name?: string; [key: string]: unknown }

// Keep the full permissions graph for the operators panel only when a dataset is focused.
export function canvasLayers<T extends object>(layers: Record<string, T | null>, datasetId: string | null): T[] {
  const values = datasetId ? [layers.content] : Object.values(layers);
  return values.filter((value): value is T => value != null);
}

interface Link { source: string; target: string; relation?: string }

// Follow provenance only. An entity with any remaining source stays visible.
export function activeGraph<T extends { nodes: Node[]; links: Link[] }>(graph: T, archived: string[]): T {  // NOSONAR (S3776)
  if (!archived.length) return graph;
  const hidden = new Set(archived);
  for (const node of graph.nodes) {
    if (node.stage === "chunk" && hidden.has(typeof node.document_id === "string" ? node.document_id : "")) hidden.add(node.id);
  }
  for (const edge of graph.links) {
    if ((edge.relation === "is_part_of" || edge.relation === "summarizes") && hidden.has(edge.target)) {
      hidden.add(edge.source);
    }
  }
  for (const node of graph.nodes) {
    const source = typeof node.source_chunk_id === "string" ? node.source_chunk_id : "";
    if (node.stage === "summary" && hidden.has(source)) hidden.add(node.id);
  }
  const removed = new Set<string>();
  const kept = new Set<string>();
  for (const edge of graph.links) {
    if (edge.relation === "made_from" && hidden.has(edge.target)) hidden.add(edge.source);
    if (edge.relation === "contains") (hidden.has(edge.source) ? removed : kept).add(edge.target);
  }
  for (const id of removed) if (!kept.has(id)) hidden.add(id);
  const links = graph.links.filter(edge => !hidden.has(edge.source) && !hidden.has(edge.target));
  const connected = new Set(links.flatMap(edge => [edge.source, edge.target]));
  for (const edge of graph.links) {
    if (edge.relation === 'belongs_to_set' && hidden.has(edge.source) && !connected.has(edge.target)) {
      hidden.add(edge.target);
    }
  }
  return { ...graph, nodes: graph.nodes.filter(node => !hidden.has(node.id)), links };
}

function metadata(node?: Node): Record<string, unknown> {
  try {
    const raw = node?.external_metadata;
    const value = typeof raw === 'string' ? JSON.parse(raw) : raw;
    return value?.popot_memory ?? {};
  } catch { return {}; }
}

export function knowledgeLabels<T extends { nodes: Node[] }>(graph: T): T {
  const byId = new Map(graph.nodes.map(node => [node.id, node]));
  const title = (node?: Node): string => {
    const value = metadata(node).title;
    return typeof value === 'string' ? value : '';
  };
  const documentTitle = (node?: Node): string => title(node) ||
    title(byId.get(String(node?.document_id ?? '')));
  return { ...graph, nodes: graph.nodes.map(node => {
    let name = '';
    if (node.stage === 'document') name = title(node);
    if (node.stage === 'chunk') {
      const label = documentTitle(node);
      if (label) name = `Fragment · ${label}`;
    }
    if (node.stage === 'summary') {
      const label = documentTitle(byId.get(String(node.source_chunk_id ?? '')));
      if (label) name = `Summary · ${label}`;
    }
    const labeled = name ? { ...node, name } : node;
    if ((Array.isArray(node.belongs_to_set) && node.belongs_to_set.length) ||
        (typeof node.source_node_set === "string" && node.source_node_set.trim())) return labeled;
    // Legacy nodes lack native source tags. Show their type without guessing a project.
    const type = node.entity_type || node.type || node.stage;
    let source = "";
    if (name) source = "ax_memory";
    else if (typeof type === "string") source = `type:${type}`;
    return source ? { ...labeled, source_node_set: source } : labeled;
  }) };
}

export type GraphView = 'Knowledge' | 'Code' | 'All';

export function codeNode(node: Node): boolean {
  const type = typeof node.type === 'string' ? node.type : '';
  return type.startsWith('Code') || ['ExternalDependency', 'ApiEndpoint', 'StorageResource'].includes(type);
}

// Keep the original payload for the inspector and the unfiltered view.
export function graphView<T extends { nodes: Node[]; links: Link[] }>(graph: T, view: GraphView): T {
  if (view === 'All' || !graph.nodes.some(codeNode)) return graph;
  if (view === 'Knowledge' && graph.nodes.some(n => !codeNode(n))) {
    const nodes = graph.nodes.filter(n => !codeNode(n));
    const ids = new Set(nodes.map(n => n.id));
    return { ...graph, nodes, links: graph.links.filter(e => ids.has(e.source) && ids.has(e.target)) };
  }

  // Collapse symbol-level calls to file edges where the index provides a file node.
  const files = new Map(graph.nodes.filter(n => n.type === 'CodeFileReference' && n.file_path)
    .map(n => [n.file_path, n.id]));
  const ids = new Map<string, string>();
  const nodes = graph.nodes.filter(n => {
    if (!codeNode(n) || n.type === 'ExternalDependency' || n.type === 'CodeExtractionAccount') return false;
    const id = n.type === 'CodeSymbol' ? files.get(n.file_path) ?? n.id : n.id;
    ids.set(n.id, id);
    return id === n.id;
  });
  const seen = new Set<string>();
  const links: Link[] = [];
  for (const edge of graph.links) {
    const source = ids.get(edge.source);
    const target = ids.get(edge.target);
    if (!source || !target || source === target) continue;
    const key = [source, target, edge.relation].join('|');
    if (seen.has(key)) continue;
    seen.add(key);
    links.push({ ...edge, source, target });
  }
  return { ...graph, nodes, links };
}
