"""Apply the small UI extension to the pinned upstream source; fail on drift."""
import shutil
import sys
from pathlib import Path

source = Path(sys.argv[1])
overlay = Path(__file__).parent
business = source / 'src/modules/business'
for name in ('linkedKnowledge.ts', 'KnowledgePanel.tsx', 'knowledgeLabels.ts'):
    shutil.copyfile(overlay / name, business / name)


def replace(path, before, after):
    text = path.read_text()
    if text.count(before) != 1:
        raise RuntimeError(f'Pinned Cognee UI contract changed: {path.name}: {before!r}')
    path.write_text(text.replace(before, after))


panel = business / 'panels/NodePanel.tsx'
replace(panel, 'interface NodePanelProps {', 'import KnowledgePanel from "../KnowledgePanel";\nimport type { KnowledgeRecord } from "../linkedKnowledge";\n\ninterface NodePanelProps {\n  knowledge: KnowledgeRecord[];')
replace(panel, 'entity, docCount, connectionCount, events, onClose,', 'entity, knowledge, docCount, connectionCount, events, onClose,')
replace(panel, 'w-72 rounded-xl', 'w-[420px] max-w-[calc(100%-2rem)] max-h-[calc(100%-6rem)] overflow-y-auto rounded-xl')
replace(panel, '      {/* The shortest-path trace', '      <KnowledgePanel records={knowledge} />\n      {/* The shortest-path trace')

view = source / 'src/app/(app)/business/BusinessView.tsx'
replace(view, 'const WHAT_IF_SPOTLIGHT_MS', 'import { linkedKnowledge } from "@/modules/business/linkedKnowledge";\n\nconst WHAT_IF_SPOTLIGHT_MS')
replace(view, '          entity={selection.selectedEntity}', '          entity={selection.selectedEntity}\n          knowledge={linkedKnowledge(selection.selectedEntity.id, scene.layerData[CONTENT_LAYER_ID])}')

layer = business / 'layers/contentLayer.ts'
replace(layer, 'import { useBrainGraph }', 'import { useMemo } from "react";\nimport { knowledgeLabels } from "../knowledgeLabels";\nimport { useBrainGraph }')
replace(layer, '    return { data: data ?? null, isLoading, error: error ?? null };',
        '    const labeled = useMemo(() => data ? knowledgeLabels(data) : null, [data]);\n'
        '    return { data: labeled, isLoading, error: error ?? null };')

sessions = source / 'src/app/(app)/sessions/page.tsx'
for name in ('sessionDiagnostics.ts', 'ProviderDiagnostics.tsx'):
    shutil.copyfile(overlay / name, sessions.parent / name)
replace(sessions, 'import { TrackPageView }',
        'import ProviderDiagnostics from "./ProviderDiagnostics";\nimport { sessionDiagnostics } from "./sessionDiagnostics";\nimport { TrackPageView }')
replace(sessions, 'Agent runs that wrote to your memory',
        'Session status tracks each agent turn. Open an AX turn for its outcome and memory health.')
replace(sessions, '  const dur = durationSeconds(detail);',
        '  const diagnostics = sessionDiagnostics(detail.traces ?? []);\n  const dur = durationSeconds(detail);')
replace(sessions, '          {detail.last_model &&', '''          {detail.session_id.startsWith("popot-") && <>
            <MetaRow label="AX outcome" value={diagnostics?.outcome ?? "Not recorded"} />
            {diagnostics?.reason && <MetaRow label="Reason" value={diagnostics.reason} />}
            {!!diagnostics?.taskErrors.length && <details>
              <summary>AX errors ({diagnostics.taskErrors.length})</summary>
              <ul>{diagnostics.taskErrors.map((error, i) => <li key={i}>{error}</li>)}</ul>
            </details>}
            {(detail.status === "failed" || diagnostics?.outcome === "blocked") &&
              <ProviderDiagnostics key={detail.session_id} sessionId={detail.session_id} refreshNonce={refreshNonce}
                unknown502={diagnostics?.taskErrors.some(e => /HTTP 502\\b/.test(e)) ?? false} />}
            <MetaRow label="Memory" value={diagnostics?.memory ?? "Not recorded"} />
            {!!diagnostics?.errors.length && <MetaRow label="Memory errors" value={diagnostics.errors.join(", ")} />}
          </>}
          {detail.last_model &&''')
