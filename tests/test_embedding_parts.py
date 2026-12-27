"""Check long inputs against the pinned Fastembed engine and local model cache."""
import json
import os
from pathlib import Path
import subprocess
import unittest


@unittest.skipUnless(os.getenv('COGNEE_HEALTH_TEST') == '1', 'requires local Cognee image and populated embedding cache')
class EmbeddingWindowTests(unittest.TestCase):
    def test_long_inputs_keep_distinct_tails_and_one_vector_per_input(self):
        root = Path(__file__).resolve().parents[1]
        config = json.loads((root / 'memory/config.json').read_text())['services']['cognee']
        model = config['environment']['EMBEDDING_MODEL']
        image = subprocess.check_output(['docker', 'inspect', '-f', '{{.Image}}', 'popot-memory-cognee-1'],
                                        text=True).strip()
        subprocess.run([
            'docker', 'run', '--rm', '--network', 'none', '-i',
            '--mount', 'type=volume,source=popot-memory_cognee-system,volume-subpath=model-cache,target=/cache,readonly',
            '-e', 'FASTEMBED_CACHE_PATH=/cache/fastembed', '-e', 'HF_HOME=/cache/huggingface',
            '-e', 'HF_HUB_OFFLINE=1',
            '-e', 'TELEMETRY_DISABLED=true', '--entrypoint', 'python', image, '-', model,
        ], check=True, timeout=90, text=True, input="""
import asyncio
import sys
import numpy as np
from cognee.infrastructure.databases.vector.embeddings.FastembedEmbeddingEngine import FastembedEmbeddingEngine

engine = FastembedEmbeddingEngine(model=sys.argv[1], dimensions=384)
prefix = 'project ' * 1100
batch = [prefix + 'тесты ' * 100, prefix + 'database ' * 100, 'project']
result = asyncio.run(engine.embed_text(batch))
assert np.shape(result) == (3, 384) and np.isfinite(result).all()
assert result.tokens > 2200
assert not np.allclose(result[0], result[1])
""")
