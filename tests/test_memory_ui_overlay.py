import runpy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
OVERLAY = ROOT / 'memory/ui'
SCRIPT = OVERLAY / 'apply-overlay.py'


def pin_upstream_tree(root):
    business = root / 'src/modules/business'
    (business / 'panels').mkdir(parents=True)
    (business / 'layers').mkdir()
    sessions = root / 'src/app/(app)/sessions'
    (sessions / 'partials').mkdir(parents=True)
    (business / 'codeGraph.ts').write_text('  "CodeInsight",')
    (business / 'getBrainGraph.ts').write_text(
        'signal?: AbortSignal,\n): Promise<Response> {\n  const params = new URLSearchParams({ max_nodes: String(MAX_NODES) });\n'
        'import readGraphStream from "./readGraphStream";\nfunction requestGraph(\n'
        '  const response = await requestPreferringStream(instance, datasetId, signal);\n')
    (business / 'useBusinessScene.ts').write_text(
        'export interface BusinessScene {\n  const brainState = useMemo(() => {\n    brainState,\n'
        'import governanceLayer from "./governanceLayer";\n'
        'Object.values(layerData).filter((d): d is VisualizationPayload => d !== null)\n'
        '}, [layerData]);\n')
    (sessions / 'partials/SelfImprovementCard.tsx').write_text(
        '{ datasetId, runs, loading }: { datasetId:\n'
        'As a session accumulates turns or goes idle, Cognee automatically runs improve():\n'
        'No graph enrichment yet. Improve runs automatically once this session accumulates turns or goes idle.\n'
        'color: "rgba(237,236,234,0.55)", lineHeight: 1.5')
    for path, body in {
        'modules/tenant/LocalProvider.tsx': '"use client";\nwindow.location.href = "/local-login";',
        'app/(auth)/local-login/partials/LocalSignInForm.tsx': '"use client";\nwindow.location.href = "/";',
        'utils/handleServerErrors.ts': 'import { redirect }\nwindow.location.href = "/local-login";',
        'app/(app)/datasets/partials/DocumentsPanel.tsx': '<DocumentList docs={docs}',
        'app/(app)/datasets/[id]/DatasetDetailPage.tsx': '<FilesTable\n',
        'app/(app)/datasets/partials/DocumentList.tsx': (
            'import type { ReactElement }\n  docs,\n  docs: Document[];\n'
            '<span style={{ flex: 1, fontSize: 13, color: "#EDECEA", overflow: "hidden", '
            'textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{displayName}</span>'),
        'app/(app)/datasets/[id]/partials/FilesTable.tsx': (
            'import type { ReactElement }\n  files,\n  files: File[];\n'
            'flex: 1, display: "flex", alignItems: "center", gap: 10\n'
            '<span title={repository ?? undefined} style={{ fontSize: 13, fontWeight: 500, '
            'color: "#EDECEA" }}>{displayName}</span>'),
    }.items():
        target = root / 'src' / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)
    (business / 'panels/NodePanel.tsx').write_text(
        'interface NodePanelProps {\n'
        '  entity, docCount, connectionCount, events, onClose,\n'
        '}\n'
        'w-72 rounded-xl\n'
        '      {/* The shortest-path trace\n')
    (root / 'src/app/(app)/business').mkdir(parents=True)
    (root / 'src/app/(app)/business/BusinessView.tsx').write_text(
        '          hoveredPrincipalId={hoveredPrincipalId}\n        />\nscene.setActiveDatasetId(id);\n'
        'className="absolute left-0 top-[68px] bottom-[208px] w-[196px]"\n'
        'const WHAT_IF_SPOTLIGHT_MS = 1;\n'
        '          entity={selection.selectedEntity}\n')
    (business / 'layers/contentLayer.ts').write_text(
        'import { useBrainGraph } from "./brain";\n'
        '    return { data: data ?? null, isLoading, error: error ?? null };\n')
    (sessions / 'page.tsx').write_text(
        'import { TrackPageView } from "./track";\n'
        'const text = "Agent runs that wrote to your memory";\n'
        '  const dur = durationSeconds(detail);\n'
        '          {detail.last_model &&\n'
        '<SelfImprovementCard datasetId=\n'
        '    case "completed":\n'
        '  const [refreshNonce, setRefreshNonce] = useState(0);\n'
        '${stats.sessions} sessions · ${Math.round(stats.success_rate * 100)}% success · $$\n'
        'const active = s.session_id === selectedId;\n'
        'statusColor(s.effective_status || s.status)\n'
        '<StatusBadge status={statusLabel(s)} />\n'
        '{shortId(s.session_id)}</span>\n'
        'function SessionDetailPanel({ detail, refreshNonce }: {\n'
        '<SessionDetailPanel detail={detail}\n'
        '  const [range, setRange]\n'
        '          {/* List */}\n'
        '          {/* Detail */}\n'
        '      {/* Header + range filter */}\n'
        'rgba(188,155,255,0.60) rgba(237,236,234,0.25)\n'
        + 'rgba(237,236,234,0.35)\n' * 9 + 'rgba(237,236,234,0.45)\n' * 5)


def test_apply_overlay_patches_the_pinned_ui_contract(tmp_path, monkeypatch):
    pin_upstream_tree(tmp_path)
    monkeypatch.setattr(sys, 'argv', [str(SCRIPT), str(tmp_path)])
    runpy.run_path(str(SCRIPT), run_name='apply_overlay_test')

    business = tmp_path / 'src/modules/business'
    for name in ('linkedKnowledge.ts', 'KnowledgePanel.tsx', 'knowledgeLabels.ts'):
        assert (business / name).read_text() == (OVERLAY / name).read_text()
    sessions = tmp_path / 'src/app/(app)/sessions'
    for name in ('sessionDiagnostics.ts', 'ProviderDiagnostics.tsx', 'WorkflowCard.tsx', 'TaskList.tsx', 'MemoryActivity.tsx', 'MemoryHealth.tsx'):
        assert (sessions / name).read_text() == (OVERLAY / name).read_text()

    assert 'activeGraph<VisualizationPayload>' in (business / 'getBrainGraph.ts').read_text()
    assert 'canvasLayers<VisualizationPayload>' in (business / 'useBusinessScene.ts').read_text()
    panel = (business / 'panels/NodePanel.tsx').read_text()
    assert 'export function requestGraph(' in (business / 'getBrainGraph.ts').read_text()
    assert 'knowledge?: React.ReactNode;' in panel
    assert 'entity, knowledge, docCount, connectionCount, events, onClose,' in panel
    assert 'w-[420px] max-w-[calc(100%-2rem)]' in panel
    assert '{knowledge}' in panel
    view = (tmp_path / 'src/app/(app)/business/BusinessView.tsx').read_text()
    assert 'aria-label="Graph view"' in view
    assert 'scene.setGraphView(mode)' in view
    assert 'X-Popot-Repository' in (business / 'getBrainGraph.ts').read_text()
    assert 'import KnowledgePanel from "@/modules/business/KnowledgePanel";' in view
    assert '<KnowledgePanel instance={cogniInstance} datasetId={scene.activeDatasetId}' in view
    assert 'entityId={selection.selectedEntity.id} graph={scene.layerData[CONTENT_LAYER_ID]}' in view
    layer = (business / 'layers/contentLayer.ts').read_text()
    assert 'import { useMemo } from "react";' in layer
    assert 'const labeled = useMemo(' in layer
    page = (sessions / 'page.tsx').read_text()
    assert 'summary?.turns[s.session_id]' in page
    assert '<TaskList summary={summary}' in page
    assert 'Issue sources' in page
    assert 'Cognee sessions' in page
    assert 'estimated $' in page
    assert 'stats.success_rate' not in page
    assert 'Task · {turn.task}' in page
    assert 'import ProviderDiagnostics from "./ProviderDiagnostics";' in page
    assert 'const diagnostics = sessionDiagnostics(detail.traces ?? []);' in page
    assert 'detail.session_id.startsWith("popot-")' in page
    assert '<ProviderDiagnostics key={detail.session_id}' in page


def test_apply_overlay_rejects_changed_upstream_contract(tmp_path, monkeypatch):
    pin_upstream_tree(tmp_path)
    (tmp_path / 'src/modules/business/layers/contentLayer.ts').write_text('changed\n')
    monkeypatch.setattr(sys, 'argv', [str(SCRIPT), str(tmp_path)])
    with pytest.raises(RuntimeError, match='Pinned Cognee UI contract changed'):
        runpy.run_path(str(SCRIPT), run_name='apply_overlay_test')
