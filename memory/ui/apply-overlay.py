"""Apply the small UI extension to the pinned upstream source; fail on drift."""
import shutil
import sys
from pathlib import Path

source = Path(sys.argv[1])
overlay = Path(__file__).parent
business = source / 'src/modules/business'
for name in ('linkedKnowledge.ts', 'KnowledgePanel.tsx', 'knowledgeLabels.ts'):
    shutil.copyfile(overlay / name, business / name)


def replace(path, before, after, *, count=1):
    text = path.read_text()
    if text.count(before) != count:
        raise RuntimeError(f'Pinned Cognee UI contract changed: {path.name}: {before!r}')
    path.write_text(text.replace(before, after))


replace(business / 'getBrainGraph.ts', 'function requestGraph(', 'export function requestGraph(')
panel = business / 'panels/NodePanel.tsx'
replace(panel, 'interface NodePanelProps {', 'interface NodePanelProps {\n  knowledge?: React.ReactNode;')
replace(panel, 'entity, docCount, connectionCount, events, onClose,', 'entity, knowledge, docCount, connectionCount, events, onClose,')
replace(panel, 'w-72 rounded-xl', 'w-[420px] max-w-[calc(100%-2rem)] max-h-[calc(100%-6rem)] overflow-y-auto rounded-xl')
replace(panel, '      {/* The shortest-path trace', '      {knowledge}\n      {/* The shortest-path trace')

view = source / 'src/app/(app)/business/BusinessView.tsx'
replace(view, 'const WHAT_IF_SPOTLIGHT_MS', 'import KnowledgePanel from "@/modules/business/KnowledgePanel";\n\nconst WHAT_IF_SPOTLIGHT_MS')
replace(view, '          entity={selection.selectedEntity}', """          entity={selection.selectedEntity}
          knowledge={scene.activeDatasetId && scene.layerData[CONTENT_LAYER_ID] &&
            <KnowledgePanel instance={cogniInstance} datasetId={scene.activeDatasetId}
              entityId={selection.selectedEntity.id} graph={scene.layerData[CONTENT_LAYER_ID]} />}""")

replace(business / 'codeGraph.ts', '  "CodeInsight",', '  "CodeInsight",\n  "CodeFlow",')
replace(view, '          hoveredPrincipalId={hoveredPrincipalId}\n        />',
        """          hoveredPrincipalId={hoveredPrincipalId}
        />
        {scene.hasCode && (
          <div role="group" aria-label="Graph view" className="mt-1 flex gap-1 rounded-lg bg-[#121A2C] p-1 text-[11px]">
            {(["Knowledge", "Code", "All"] as const).map(mode => (
              <button key={mode} type="button" aria-pressed={scene.graphView === mode}
                className="rounded px-2 py-1 text-[#B0BDD4] hover:text-white aria-pressed:bg-[#23485B] aria-pressed:text-[#83EAF2]"
                onClick={() => {
                  selection.clearSelection();
                  setFocusSets(null);
                  setFocusTypes(null);
                  setSelectedSourceName(null);
                  setSpotlight(null);
                  scene.setGraphView(mode);
                }}>{mode}</button>
            ))}
          </div>
        )}""")
replace(view, 'className="absolute left-0 top-[68px] bottom-[208px] w-[196px]"',
        'className={"absolute left-0 bottom-[208px] w-[196px] " + (scene.hasCode ? "top-[106px]" : "top-[68px]")}')
replace(view, 'scene.setActiveDatasetId(id);', 'scene.setActiveDatasetId(id);\n            scene.setGraphView("Knowledge");')

graph = business / 'getBrainGraph.ts'
replace(graph, 'signal?: AbortSignal,\n): Promise<Response> {\n  const params = new URLSearchParams',
        'signal?: AbortSignal,\n  full = false,\n): Promise<Response> {\n  const params = new URLSearchParams')
replace(graph, 'max_nodes: String(MAX_NODES) });', 'max_nodes: String(MAX_NODES) });\n  if (full) params.set("full", "true");')
replace(graph, 'import readGraphStream from', 'import { activeGraph } from "./knowledgeLabels";\nimport readGraphStream from')
replace(graph, '  const response = await requestPreferringStream(instance, datasetId, signal);',
        """  const status = await instance.fetch("/v1/popot/memory-health/" + encodeURIComponent(datasetId) +
    "/archived", { signal });
  if (!status.ok) throw new Error("Cannot load archived document IDs");
  const archived: string[] = await status.json();
  const repository = status.headers.get("X-Popot-Repository") === "1";
  if (archived.length || repository) {
    const response = await requestGraph(instance, datasetId, JSON_ACCEPT, signal, repository);
    if (!response.ok) throw new Error("Cannot load graph content");
    return activeGraph<VisualizationPayload>(await response.json(), archived);
  }
  const response = await requestPreferringStream(instance, datasetId, signal);""")

scene = business / 'useBusinessScene.ts'
replace(scene, 'import governanceLayer from', 'import { canvasLayers, codeNode, graphView, type GraphView } from "./knowledgeLabels";\nimport governanceLayer from')
replace(scene, 'export interface BusinessScene {', """export interface BusinessScene {
  hasCode: boolean;
  graphView: GraphView;
  setGraphView: (mode: GraphView) => void;""")
replace(scene, '  const brainState = useMemo(() => {', """  const [mode, setGraphView] = useState<GraphView>("Knowledge");
  const hasCode = Boolean(content.data?.nodes.some(codeNode));
  const selected = mode === "Knowledge" && hasCode && !content.data?.nodes.some(n => !codeNode(n)) ? "Code" : mode;
  const brainState = useMemo(() => {""")
replace(scene, '    brainState,', '    brainState, hasCode, graphView: selected, setGraphView,')
replace(scene, 'Object.values(layerData).filter((d): d is VisualizationPayload => d !== null)',
        'canvasLayers<VisualizationPayload>(layerData, activeDatasetId).map(p => graphView(p, selected))')
replace(scene, '}, [layerData]);', '}, [layerData, activeDatasetId, selected]);')

layer = business / 'layers/contentLayer.ts'
replace(layer, 'import { useBrainGraph }', 'import { useMemo } from "react";\nimport { knowledgeLabels } from "../knowledgeLabels";\nimport { useBrainGraph }')
replace(layer, '    return { data: data ?? null, isLoading, error: error ?? null };',
        '    const labeled = useMemo(() => data ? knowledgeLabels(data) : null, [data]);\n'
        '    return { data: labeled, isLoading, error: error ?? null };')

sessions = source / 'src/app/(app)/sessions/page.tsx'
for name in ('sessionDiagnostics.ts', 'ProviderDiagnostics.tsx', 'WorkflowCard.tsx', 'TaskList.tsx', 'MemoryActivity.tsx', 'MemoryHealth.tsx', 'sessions.module.css'):
    shutil.copyfile(overlay / name, sessions.parent / name)
# The pinned Sessions page uses translucent text on dark panels and selected rows.
for opacity, count in (('0.25', 1), ('0.35', 9), ('0.45', 5)):
    replace(sessions, f'rgba(237,236,234,{opacity})', 'rgba(237,236,234,0.68)', count=count)
replace(sessions, 'rgba(188,155,255,0.60)', '#D3BAFF')
replace(sessions, 'import { TrackPageView }',
        'import styles from "./sessions.module.css";\nimport MemoryHealth from "./MemoryHealth";\nimport MemoryActivity from "./MemoryActivity";\nimport ProviderDiagnostics from "./ProviderDiagnostics";\nimport TaskList from "./TaskList";\nimport { sessionDiagnostics, workerObservation, taskCounts, type TaskSummary, type Turn } from "./sessionDiagnostics";\nimport { TrackPageView }')
replace(sessions, 'Agent runs that wrote to your memory',
        'Tasks combine related agent turns. Each task shows the latest outcome across continuations.')
replace(sessions, '    case "completed":', '''    case "waiting approval":
    case "waiting user": return "#FACC15";
    case "partial": return "#93C5FD";
    case "blocked": return "#FB923C";
    case "recovered": return "#5EEAD4";
    case "completed":''')
refresh = '  const [refreshNonce, setRefreshNonce] = useState(0);'
replace(sessions, refresh, refresh + '''
  const [summary, setSummary] = useState<TaskSummary | null>(null);
  useEffect(() => {
    if (!cogniInstance) return;
    const controller = new AbortController();
    const { signal } = controller;
    setSummary(null);
    cogniInstance.fetch("/v1/popot/turn-status?range=" + range, { signal })
      .then(response => response.ok ? response.json() : null)
      .then(data => { if (!signal.aborted) setSummary(data); })
      .catch(() => { if (!signal.aborted) setSummary(null); });
    return () => controller.abort();
  }, [cogniInstance, range, refreshNonce]);
  const rate = taskCounts(summary);
''')
replace(sessions, '          {/* List */}', '''          <TaskList summary={summary} selected={selectedId} select={selectSession}>''')
replace(sessions, '          {/* Detail */}', '''          </TaskList>
          {/* Detail */}''')
replace(sessions, '${stats.sessions} sessions · ${Math.round(stats.success_rate * 100)}% success · $$',
        '${stats.sessions} Cognee sessions · ${rate} · estimated $$')
replace(sessions, 'const active = s.session_id === selectedId;', '''const active = s.session_id === selectedId;
                const turn = summary?.turns[s.session_id];
                const label = turn?.status ?? statusLabel(s);''')
replace(sessions, 'statusColor(s.effective_status || s.status)', 'statusColor(label)')
replace(sessions, '<StatusBadge status={statusLabel(s)} />', '<StatusBadge status={label} />')
replace(sessions, '{shortId(s.session_id)}</span>', '''{shortId(s.session_id)}</span>
                      {turn?.task && <div style={{ fontSize: 11, color: "#DEDCE6" }}>Task · {turn.task}</div>}''')
replace(sessions, 'function SessionDetailPanel({ detail, refreshNonce }: {',
        'function SessionDetailPanel({ detail, refreshNonce, turn }: { turn?: Turn;')
replace(sessions, '<SessionDetailPanel detail={detail}',
        '<SessionDetailPanel turn={summary?.turns[detail.session_id]} detail={detail}')
improvement = sessions.parent / 'partials/SelfImprovementCard.tsx'
replace(sessions, '<SelfImprovementCard datasetId=',
        '<SelfImprovementCard isAx={detail.session_id.startsWith("popot-")} datasetId=')
replace(improvement, '{ datasetId, runs, loading }: { datasetId:',
        '{ isAx, datasetId, runs, loading }: { isAx: boolean; datasetId:')
replace(improvement, 'As a session accumulates turns or goes idle, Cognee automatically runs improve():',
        'When Cognee runs improve(),')
replace(improvement, 'No graph enrichment yet. Improve runs automatically once this session accumulates turns or goes idle.',
        'No graph enrichment recorded for this session.'
        '{isAx && " See Project memory for AX feedback and saved notes."}')
replace(improvement, 'color: "rgba(237,236,234,0.55)", lineHeight: 1.5',
        'color: "#DEDCE6", lineHeight: 1.5')
replace(sessions, '  const dur = durationSeconds(detail);',
        '  const diagnostics = sessionDiagnostics(detail.traces ?? []);\n  const dur = durationSeconds(detail);')
replace(sessions, '          {detail.last_model &&', '''          {detail.session_id.startsWith("popot-") && <div className={styles.diagnostics}>
            {turn?.task && <MetaRow label="Task outcome" value={turn.task} />}
            {turn && <MetaRow label="Attempt" value={turn.status} />}
            {!!turn?.issues?.length && <MetaRow label="Issue sources" value={turn.issues.join(" · ")} />}
            <MetaRow label="Original AX outcome" value={diagnostics?.outcome ?? "Not recorded"} />
            {diagnostics?.reason && <MetaRow label="Reason" value={diagnostics.reason} />}
            {!!diagnostics?.taskErrors.length && <details>
              <summary>AX errors ({diagnostics.taskErrors.length})</summary>
              <ul>{diagnostics.taskErrors.map((error, i) => <li key={i}>{error}</li>)}</ul>
            </details>}
            <MemoryActivity key={"memory-" + detail.session_id} sessionId={detail.session_id}
                history={diagnostics} refreshNonce={refreshNonce} />
            <ProviderDiagnostics key={detail.session_id} sessionId={detail.session_id} refreshNonce={refreshNonce}
                unknown502={diagnostics?.taskErrors.some(e => /HTTP 502\\b/.test(e)) ?? false} />
          </div>}
          {detail.last_model &&''')

# Probes can finish before Cognee creates a turn. Render the linked AX worker
# independently of the selected date range and Cognee's paginated session list.
replace(sessions, '  const [range, setRange]', """  const [workerLink, setWorkerLink] = useState<{id: string; at: number} | null>(null);
  useEffect(() => {
    setWorkerLink(workerObservation(window.location.search));
  }, []);
  const [range, setRange]""")
replace(sessions, '      {/* Header + range filter */}', """      {workerLink && <div className={styles.diagnostics} style={{ padding: "12px 32px", overflowY: "auto", flexShrink: 0 }}>
        <ProviderDiagnostics sessionId={workerLink.id} at={workerLink.at} refreshNonce={refreshNonce} />
      </div>}
      <MemoryHealth />
      {/* Header + range filter */}""")

local_provider = source / 'src/modules/tenant/LocalProvider.tsx'
sign_in = source / 'src/app/(auth)/local-login/partials/LocalSignInForm.tsx'
error_handler = source / 'src/utils/handleServerErrors.ts'
redirect_import = 'import { localWorkerRedirect } from "@/app/(app)/sessions/sessionDiagnostics";'
for page in (local_provider, sign_in):
    replace(page, '"use client";', '"use client";\n' + redirect_import)
replace(error_handler, 'import { redirect }', redirect_import + '\nimport { redirect }')
for page in (local_provider, error_handler):
    replace(page, 'window.location.href = "/local-login";',
            'window.location.href = localWorkerRedirect("/local-login", window.location);')
replace(sign_in, 'window.location.href = "/";', 'window.location.href = localWorkerRedirect("/", window.location);')

datasets = source / 'src/app/(app)/datasets'
shutil.copyfile(overlay / 'DocumentPreview.tsx', datasets / 'partials/DocumentPreview.tsx')
replace(datasets / 'partials/DocumentsPanel.tsx', '<DocumentList docs={docs}',
        '<DocumentList key={selectedId} datasetId={selectedId} docs={docs}')
replace(datasets / '[id]/DatasetDetailPage.tsx', '<FilesTable\n', '<FilesTable datasetId={datasetId}\n')
documents = datasets / 'partials/DocumentList.tsx'
files = datasets / '[id]/partials/FilesTable.tsx'
for table, prop, path in ((documents, 'docs', './'), (files, 'files', '../../partials/')):
    replace(table, 'import type { ReactElement }', f'import DocumentPreview from "{path}DocumentPreview";\nimport type {{ ReactElement }}')
    replace(table, f'  {prop},\n', f'  datasetId,\n  {prop},\n')
    replace(table, f'  {prop}: ', f'  datasetId?: string;\n  {prop}: ')
replace(documents,
        '<span style={{ flex: 1, fontSize: 13, color: "#EDECEA", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{displayName}</span>',
        '{datasetId ? <DocumentPreview datasetId={datasetId} documentId={doc.id} name={displayName} /> : <span>{displayName}</span>}')
replace(files, 'flex: 1, display: "flex", alignItems: "center", gap: 10',
        'flex: 1, minWidth: 0, display: "flex", alignItems: "center", gap: 10')
replace(files, '<span title={repository ?? undefined} style={{ fontSize: 13, fontWeight: 500, color: "#EDECEA" }}>{displayName}</span>',
        'datasetId ? <DocumentPreview datasetId={datasetId} documentId={file.id} name={displayName} /> : <span>{displayName}</span>')
