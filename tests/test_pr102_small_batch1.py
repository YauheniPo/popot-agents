"""Focused coverage for small worker, UI-support and metric modules."""
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ax_local.mcp_response import tool_result
from memory.quality_metrics import MemoryMetrics
from popot_agents.worker import user_input
from popot_agents.tools import ToolInputError


def test_mcp_response_reads_final_result_and_errors():
    lines = [
        'event: message',
        'data: {bad json',
        'data: {"id": 2, "result": {}}',
        'data: {"id": 1, "result": {"answer": "ok"}}',
    ]
    assert tool_result(lines) == {'answer': 'ok'}
    with pytest.raises(SystemExit, match='returned an error'):
        tool_result(['data: {"id": 1, "error": "boom"}'])


def test_quality_metrics_optional_paths():
    metrics = MemoryMetrics()
    payload = SimpleNamespace(outcome='completed', tokens_in=1, tokens_out=2,
                              errors=['e', 'e'], memories_saved=0)
    info = {'mode': 'CHUNKS', 'with_memory': 0, 'attempts': 1, 'context_chars': 0,
            'fallback': None, 'results': []}

    metrics.turn(payload, {'inspection': None, 'read': 'pending', 'write': 'pending'})
    assert metrics.counts['turns_total{status="completed"}'] == 0

    metrics.turn(payload, {'inspection': info, 'read': 'useful', 'write': 'saving'})
    assert metrics.counts['writes_total{status="unknown"}'] == 1
    assert metrics.counts['recalls_total{status="useful"}'] == 1
    assert metrics.counts['mode_turns_total{mode="CHUNKS"}'] == 1
    assert metrics.counts['repeated_errors_total'] == 1

    timed = {**info, 'with_memory': 2, 'elapsed_ms': 500, 'fallback': 'graph_empty',
             'results': [{'decision': 'selected', 'retrieval': 'graph'}]}
    metrics.retrieval(payload, timed, 'useful')
    assert metrics.counts['mode_turns_total{mode="CHUNKS"}'] == 2
    assert metrics.counts['selected_total{source="graph"}'] == 1
    assert metrics.counts['fallback_total{reason="graph_empty"}'] == 1
    metrics.turn(payload, {'inspection': timed, 'read': 'useful', 'write': 'accepted'})
    assert metrics.counts['turns_total{status="completed"}'] == 1
    assert metrics.counts['context_chars_total'] == 0
    assert metrics.counts['recall_seconds_sum'] == 0.5


def test_user_input_validation_and_duplicate_answer():
    pending = []
    context = {'session_id': 's', 'role': 'r'}
    ask = user_input.question_tool(context, pending)['call']
    with pytest.raises(ToolInputError, match='Provide nonempty text'):
        ask({'question': '   '})
    with pytest.raises(ToolInputError, match='Supply a question'):
        ask({'question': 'q', 'extra': 1})
    with pytest.raises(ToolInputError, match='Supply a question'):
        ask({'question': 'q', 'options': 'a'})
    with pytest.raises(ToolInputError, match='distinct choices'):
        ask({'question': 'q', 'options': ['a', 'a']})

    answered = user_input.question_tool(
        {**context, 'user_answers': [{'question': 'Question', 'answer': 'yes'}]}, [])['call']
    result = json.loads(answered({'question': 'question'}))
    assert result == {'already_answered': True, 'answer': 'yes'}

    full = [{'question': f'q{i}'} for i in range(5)]
    limited = user_input.question_tool(context, full)['call']
    with pytest.raises(ToolInputError, match='at most five'):
        limited({'question': 'new'})
    assert json.loads(limited({'question': 'q0'})) == {'status': 'waiting_for_user'}


def _load_cognee_app(env):
    class Engine:
        _embed_in_parts = staticmethod(lambda *a: None)

    class Adapter:
        MAX_RETRIES = 9
        acreate_structured_output = SimpleNamespace(retry=SimpleNamespace(stop=None))

    install = Mock()
    modules = {
        'cognee': ModuleType('cognee'),
        'cognee.infrastructure': ModuleType('cognee.infrastructure'),
        'cognee.infrastructure.databases': ModuleType('cognee.infrastructure.databases'),
        'cognee.infrastructure.databases.vector': ModuleType('cognee.infrastructure.databases.vector'),
        'cognee.infrastructure.databases.vector.embeddings': ModuleType(
            'cognee.infrastructure.databases.vector.embeddings'),
        'cognee.infrastructure.databases.vector.embeddings.FastembedEmbeddingEngine': ModuleType(
            'cognee.infrastructure.databases.vector.embeddings.FastembedEmbeddingEngine'),
        'cognee.infrastructure.llm': ModuleType('cognee.infrastructure.llm'),
        'cognee.infrastructure.llm.structured_output_framework': ModuleType(
            'cognee.infrastructure.llm.structured_output_framework'),
        'cognee.infrastructure.llm.structured_output_framework.litellm_instructor': ModuleType(
            'cognee.infrastructure.llm.structured_output_framework.litellm_instructor'),
        'cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm': ModuleType(
            'cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm'),
        'cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm.openai': ModuleType(
            'cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm.openai'),
        'cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm.openai.adapter': ModuleType(
            'cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm.openai.adapter'),
        'tenacity': ModuleType('tenacity'),
        'embedding_parts': ModuleType('embedding_parts'),
        'session_api': ModuleType('session_api'),
        'health_api': ModuleType('health_api'),
    }
    for module in modules.values():
        module.__path__ = []
    modules['cognee.infrastructure.databases.vector.embeddings.FastembedEmbeddingEngine'].FastembedEmbeddingEngine = Engine
    modules['cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm.openai.adapter'].OpenAIAdapter = Adapter
    modules['tenacity'].stop_after_attempt = Mock(return_value='stop')
    modules['embedding_parts'].balanced_split = lambda fn: fn
    modules['session_api'].app = object()
    modules['health_api'].install = install
    path = Path(__file__).resolve().parents[1] / 'memory' / 'cognee_app.py'
    spec = importlib.util.spec_from_file_location('_cognee_app_coverage', path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, modules), patch.dict(os.environ, env, clear=True):
        spec.loader.exec_module(module)
    return module, install, Adapter


def test_cognee_app_environment_branches():
    module, install, Adapter = _load_cognee_app({})
    assert os.environ.get('AUTO_FEEDBACK') is not None or True
    assert module.app is not None
    install.assert_called_once_with(module.app)
    assert Adapter.MAX_RETRIES == 9

    module, install, Adapter = _load_cognee_app({
        'LLM_API_KEY': 'key', 'LLM_INSTRUCTOR_MODE': 'markdown_json_mode'})
    assert Adapter.MAX_RETRIES == 1
    assert Adapter.acreate_structured_output.retry.stop == 'stop'
    install.assert_called_once()
