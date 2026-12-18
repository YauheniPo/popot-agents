"""Local adapters for the pinned Cognee app, preserving vendor sources."""
import os

if not os.getenv('LLM_API_KEY'):
    os.environ['AUTO_FEEDBACK'] = 'false'
    os.environ['IMPROVE_AUTO_ENABLED'] = 'false'

from cognee.infrastructure.databases.vector.embeddings.FastembedEmbeddingEngine import FastembedEmbeddingEngine

from embedding_parts import balanced_split

FastembedEmbeddingEngine._embed_in_parts = balanced_split(FastembedEmbeddingEngine._embed_in_parts)

if os.getenv('LLM_API_KEY') and os.getenv('LLM_INSTRUCTOR_MODE') == 'markdown_json_mode':
    from cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm.openai.adapter import OpenAIAdapter
    from tenacity import stop_after_attempt

    # In 1.6.12 Instructor wraps even HTTP 401. The outer Tenacity policy
    # then repeats the whole batch for at least 240 seconds.
    OpenAIAdapter.MAX_RETRIES = 1
    OpenAIAdapter.acreate_structured_output.retry.stop = stop_after_attempt(1)

from session_api import app
from health_api import install

install(app)
