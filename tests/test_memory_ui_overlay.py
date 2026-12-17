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
    sessions.mkdir(parents=True)
    (business / 'panels/NodePanel.tsx').write_text(
        'interface NodePanelProps {\n'
        '  entity, docCount, connectionCount, events, onClose,\n'
        '}\n'
        'w-72 rounded-xl\n'
        '      {/* The shortest-path trace\n')
    (root / 'src/app/(app)/business').mkdir(parents=True)
    (root / 'src/app/(app)/business/BusinessView.tsx').write_text(
        'const WHAT_IF_SPOTLIGHT_MS = 1;\n'
        '          entity={selection.selectedEntity}\n')
    (business / 'layers/contentLayer.ts').write_text(
        'import { useBrainGraph } from "./brain";\n'
        '    return { data: data ?? null, isLoading, error: error ?? null };\n')
    (sessions / 'page.tsx').write_text(
        'import { TrackPageView } from "./track";\n'
        'const text = "Agent runs that wrote to your memory";\n'
        '  const dur = durationSeconds(detail);\n'
        '          {detail.last_model &&\n')


def test_apply_overlay_patches_the_pinned_ui_contract(tmp_path, monkeypatch):
    pin_upstream_tree(tmp_path)
    monkeypatch.setattr(sys, 'argv', [str(SCRIPT), str(tmp_path)])
    runpy.run_path(str(SCRIPT), run_name='apply_overlay_test')

    business = tmp_path / 'src/modules/business'
    for name in ('linkedKnowledge.ts', 'KnowledgePanel.tsx', 'knowledgeLabels.ts'):
        assert (business / name).read_text() == (OVERLAY / name).read_text()
    sessions = tmp_path / 'src/app/(app)/sessions'
    for name in ('sessionDiagnostics.ts', 'ProviderDiagnostics.tsx'):
        assert (sessions / name).read_text() == (OVERLAY / name).read_text()

    panel = (business / 'panels/NodePanel.tsx').read_text()
    assert 'import KnowledgePanel from "../KnowledgePanel";' in panel
    assert 'knowledge: KnowledgeRecord[];' in panel
    assert 'entity, knowledge, docCount, connectionCount, events, onClose,' in panel
    assert 'w-[420px] max-w-[calc(100%-2rem)]' in panel
    assert '<KnowledgePanel records={knowledge} />' in panel
    view = (tmp_path / 'src/app/(app)/business/BusinessView.tsx').read_text()
    assert 'import { linkedKnowledge } from "@/modules/business/linkedKnowledge";' in view
    assert 'knowledge={linkedKnowledge(selection.selectedEntity.id,' in view
    layer = (business / 'layers/contentLayer.ts').read_text()
    assert 'import { useMemo } from "react";' in layer
    assert 'const labeled = useMemo(' in layer
    page = (sessions / 'page.tsx').read_text()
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
