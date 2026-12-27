"""Local adapters for the pinned Cognee app, preserving vendor sources."""
import os

if not os.getenv('LLM_API_KEY'):
    os.environ['AUTO_FEEDBACK'] = 'false'
    os.environ['IMPROVE_AUTO_ENABLED'] = 'false'

if os.getenv('LLM_API_KEY') and os.getenv('LLM_INSTRUCTOR_MODE') == 'markdown_json_mode':
    from cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm.openai.adapter import OpenAIAdapter
    from tenacity import stop_after_attempt

    # Bound both Instructor retries and the outer Tenacity retry of the
    # whole batch, including errors wrapped by Instructor.
    OpenAIAdapter.MAX_RETRIES = 1
    OpenAIAdapter.acreate_structured_output.retry.stop = stop_after_attempt(1)

from session_api import app
from health_api import install

install(app)
