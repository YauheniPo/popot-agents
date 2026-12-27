"""The pinned Cognee app adapter must bound model retries without patching Fastembed."""
import importlib.util
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / 'memory' / 'cognee_app.py'


class CogneeAppAdapterTests(unittest.TestCase):
    def test_app_starts_without_private_fastembed_hooks(self):
        session_api = types.ModuleType('session_api')
        session_api.app = object()
        stubs = {'session_api': session_api, 'health_api': types.SimpleNamespace(install=unittest.mock.Mock()),
                 'cognee': types.ModuleType('cognee')}
        adapter = type('OpenAIAdapter', (), {'MAX_RETRIES': 2, 'acreate_structured_output':
                       types.SimpleNamespace(retry=types.SimpleNamespace(stop=None))})
        stubs['cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm.openai.adapter'] = (
            types.SimpleNamespace(OpenAIAdapter=adapter))
        stubs['tenacity'] = types.SimpleNamespace(stop_after_attempt=lambda n: n)
        with patch.dict(sys.modules, stubs), patch.dict(os.environ, LLM_API_KEY='fixture',
                                                         LLM_INSTRUCTOR_MODE='markdown_json_mode'):
            spec = importlib.util.spec_from_file_location('cognee_app_under_test', MODULE)
            loaded = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(loaded)
        self.assertEqual(adapter.MAX_RETRIES, 1)
        self.assertEqual(adapter.acreate_structured_output.retry.stop, 1)
        stubs['health_api'].install.assert_called_once_with(session_api.app)
        self.assertIs(loaded.app, session_api.app)
