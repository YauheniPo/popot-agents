"""Model interpretation of acceptance criteria, bounded by explicit resource identifiers."""
import json
import re
import uuid
from urllib import request

from popot_agents.artifacts import MAX_ARTIFACTS
from popot_agents.prompts import render_prompt
from popot_agents.runtime_config import RUNTIME
from .verification import requested_pull_request


class ContractError(ValueError):
    """No executable acceptance contract was obtained."""

    @property
    def offline(self):
        return (getattr(self.__cause__, 'headers', None) or {}).get('X-Popot-Network') == 'offline'


_PATH = re.compile(r'(?<![\w/.-])(?:/workspace/)?artifacts/([a-zA-Z0-9][a-zA-Z0-9._-]{0,199})(?![\w./-])')


def _readiness(target, value):
    if value is None:
        return None
    if not target or not isinstance(value, dict) or set(value) != {
            'mode', 'coverage_scope', 'minimum_coverage', 'issues'}:
        raise ContractError('Invalid PR criteria')
    scope, minimum = value['coverage_scope'], value['minimum_coverage']
    if (value['mode'] not in ('repair', 'assess') or type(value['issues']) is not bool
            or scope not in ('patch', 'project', 'none', 'unspecified')
            or type(minimum) not in (int, float) or not 0 <= minimum <= 100
            or (scope in ('none', 'unspecified') and minimum != 0)):
        raise ContractError('Invalid PR criteria')
    return {**target, 'coverage_scope': scope, 'minimum_coverage': minimum,
            'issues': value['issues'], 'repair': value['mode'] == 'repair'}


def _artifacts(items, names, texts):  # NOSONAR (S3776)
    if not isinstance(items, list) or len(items) > MAX_ARTIFACTS:
        raise ContractError('Invalid artifact criteria')
    result = {}
    for item in items:
        if not isinstance(item, dict) or set(item) - {'name', 'copy', 'literal'}:
            raise ContractError('Invalid artifact criteria')
        name = item.get('name')
        if not isinstance(name, str) or name not in names or name in result:
            raise ContractError('Unexpected artifact name')
        if 'copy' in item and item['copy'] is not True:
            raise ContractError('Invalid copy requirement')
        if 'literal' in item:
            literal = item['literal']
            if not isinstance(literal, str) or not literal.removesuffix('\n') or not any(
                    literal.removesuffix('\n') in text for text in texts):
                raise ContractError('Literal missing from the assignment')
        elif not item.get('copy'):
            raise ContractError('Missing artifact requirement')
        result[name] = item
    return result


def interpret(texts, complete, *, artifacts_only=False, answers=()):
    target = None if artifacts_only else requested_pull_request([{'role': 'user', 'content': t} for t in texts])
    if not isinstance(target, dict):
        target = None
    names = {path for text in texts for path in _PATH.findall(text)}
    names.update({path.removesuffix('.') for path in names})
    if not target and not names:
        return {'pr_requirements': None, 'artifact_requirements': {}}
    data = {'instructions': texts, 'answers': answers, 'pull_request': target, 'artifact_names': sorted(names)}
    messages = [{'role': 'system', 'content': render_prompt('workflow/task_contract')},
                {'role': 'user', 'content': json.dumps(data, ensure_ascii=False)}]
    try:
        result = json.loads(complete(messages))
    except (TypeError, ValueError, KeyError, IndexError, OSError) as exc:
        raise ContractError('Task criteria unavailable. No action taken.') from exc
    if not isinstance(result, dict) or set(result) != {'pr', 'artifacts'}:
        raise ContractError('Invalid task criteria')
    return {'pr_requirements': _readiness(target, result['pr']),
            'artifact_requirements': _artifacts(result['artifacts'], names, texts)}


def model_contract(texts, *, base_url, model, headers, timeout, parameters, **options):
    def complete(messages):
        if not timeout or timeout <= 0:
            raise ContractError('No time left for task interpretation')
        payload = {**parameters, 'model': model, 'messages': messages, 'stream': False,
                   'tool_choice': 'none', 'response_format': {'type': 'json_object'}}
        call = request.Request(base_url + '/chat/completions', data=json.dumps(payload).encode(),
                               headers={**headers, 'X-Popot-Request-Id': uuid.uuid4().hex})
        with request.urlopen(call, timeout=min(timeout, RUNTIME['timeouts']['model_request_seconds'])) as response:
            return json.load(response)['choices'][0]['message']['content']
    return interpret(texts, complete, **options)
