import { useQuery } from '@tanstack/react-query';
import type { CogneeInstance } from '@/modules/instances/types';
import { requestGraph } from './getBrainGraph';
import { codeNode, knowledgeLabels } from './knowledgeLabels';
import { linkedKnowledge, safeSourceUrl } from './linkedKnowledge';
import type { VisualizationPayload } from './types';

function readableText(text: string): string {
  try { return JSON.stringify(JSON.parse(text), null, 2); } catch { return text; }
}

interface PanelProps {
  instance: CogneeInstance;
  datasetId: string;
  entityId: string;
  graph: VisualizationPayload;
}

const sections = { symbols: 'Definitions', imports: 'Imports', outgoing: 'Uses', incoming: 'Used by' };
type Section = keyof typeof sections;
type FileDetails = Record<Section, string[]> & {
  path?: string;
  purpose?: string;
  indexed_at?: number;
  totals: Record<Section, number>;
};

function FilePanel({ instance, datasetId, entityId }: PanelProps) {
  const details = useQuery<FileDetails>({
    queryKey: ['code-details', instance.instanceId, datasetId, entityId],
    queryFn: async ({ signal }) => {
      const params = new URLSearchParams({ dataset_id: datasetId, node_id: entityId });
      const response = await instance.fetch('/v1/popot/code-graph?' + params, { signal });
      if (!response.ok) throw new Error('Cannot load dependencies');
      return response.json();
    },
    retry: false,
  });
  const file = details.data;
  if (details.isError) return <button className="underline" onClick={() => details.refetch()}>Retry loading dependencies</button>;
  if (!file) return <output>Reading code graph…</output>;
  if (!file.path) return <p>No source file linked in this index.</p>;
  const names = file.symbols.slice(0, 3).map(s => s.split(' · ')[0]).join(', ');
  return (
    <section aria-label="Code details" className="mt-4 border-t border-[#2A3652] pt-3 text-xs">
      <h3 className="break-all font-semibold text-[#43D9E8]">{file.path}</h3>
      <p className="mt-2 leading-relaxed">{file.purpose || (names ? 'Defines ' + names : 'No module description available.')}</p>
      <p className="mt-1 text-[#B0BDD4]">Static analysis{file.indexed_at ? ' · ' + new Date(file.indexed_at * 1000).toLocaleString() : ''}</p>
      {(Object.keys(sections) as Section[]).map(key => (
        <details key={key} className="mt-3" open={key === 'symbols'}>
          <summary className="cursor-pointer font-semibold">{sections[key]} · {file.totals[key]}</summary>
          <ul>{file[key].map(item => <li key={item} className="mt-1 break-all font-mono">{item}</li>)}</ul>
          {file.totals[key] > file[key].length && <p>Showing the first {file[key].length} entries.</p>}
        </details>
      ))}
    </section>
  );
}

export default function KnowledgePanel(props: PanelProps) {
  const node = props.graph.nodes.find(n => n.id === props.entityId);
  return node && codeNode(node) ? <FilePanel {...props} /> : <SavedKnowledge {...props} />;
}

function SavedKnowledge({ instance, datasetId, entityId, graph }: PanelProps) {
  const compact = linkedKnowledge(entityId, graph);
  const needsText = compact.some(record => !record.text);
  const details = useQuery({
    queryKey: ['knowledge-details', instance.instanceId, datasetId],
    queryFn: async ({ signal }) => {
      const response = await requestGraph(instance, datasetId, 'application/json', signal);
      return knowledgeLabels<VisualizationPayload>(await response.json());
    },
    enabled: needsText,
    staleTime: 30_000,
    retry: false,
  });
  const records = needsText && details.data ? linkedKnowledge(entityId, graph, details.data) : compact;
  const missing = records.some(record => !record.text);
  return (
    <section aria-label="Saved knowledge" className="mt-4 border-t border-[#2A3652] pt-3">
      <h3 className="font-semibold text-[#43D9E8]">Saved knowledge · {records.length}</h3>
      <p className="mt-1 text-xs text-[#B0BDD4]">Source excerpts linked to this entity in the selected brain.</p>
      {missing && details.isFetching && <output>Loading source text…</output>}
      {missing && details.isError && <p role="alert">Could not load source text.{' '}
        <button className="underline" onClick={() => details.refetch()}>Retry</button>
      </p>}
      {records.length === 0 && <p className="mt-2 text-xs">No linked text fragments in the loaded graph.</p>}
      <div className="mt-2 flex flex-col gap-3">
        {records.map(record => {
          const sourceUrl = safeSourceUrl(record.sourceUri);
          return (
            <article key={record.id} className="rounded-lg border border-[#2A3652] p-3">
              <div className="break-words text-xs font-semibold">{record.documentName || 'Source document'}</div>
              {(record.recordedAt || record.createdAt) && <div className="mt-1 text-xs text-[#B0BDD4]">
                {record.recordedAt ? 'Recorded: ' : 'Ingested: '}{record.recordedAt || record.createdAt}
              </div>}
              {record.sourceUri && <div className="mt-1 break-all text-xs">
                Source: {sourceUrl ? <a href={sourceUrl} target="_blank" rel="noopener noreferrer" className="text-[#43D9E8] underline">{record.sourceUri}</a> : <span>{record.sourceUri}</span>}
              </div>}
              {(record.text || (!details.isFetching && !details.isError)) &&
                <pre className="mt-2 whitespace-pre-wrap break-words font-sans text-xs leading-relaxed">{record.text ? readableText(record.text) : 'Text is unavailable in the loaded graph.'}</pre>}
              {Object.keys(record.provenance).length > 0 && <details className="mt-2 text-xs text-[#B0BDD4]">
                <summary className="cursor-pointer">Evidence and record metadata</summary>
                <pre className="mt-1 whitespace-pre-wrap break-words">{JSON.stringify(record.provenance, null, 2)}</pre>
              </details>}
              {record.summaries.length > 0 && <details className="mt-2 text-xs text-[#B0BDD4]">
                <summary className="cursor-pointer">Extracted summaries · {record.summaries.length}</summary>
                <p className="mt-1">Automatically extracted; verify against the source excerpt above.</p>
                {record.summaries.map((text, i) => <p key={i} className="mt-2 whitespace-pre-wrap break-words">{text}</p>)}
              </details>}
              <details className="mt-2 text-xs text-[#B0BDD4]">
                <summary className="cursor-pointer">Graph provenance</summary>
                <p className="mt-1 break-all">Fragment: {record.id}</p>
                {record.documentId && <p className="break-all">Document: {record.documentId}</p>}
              </details>
            </article>
          );
        })}
      </div>
    </section>
  );
}
