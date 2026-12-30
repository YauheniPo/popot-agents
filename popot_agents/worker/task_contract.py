"""Model interpretation of acceptance criteria, bounded by explicit resource identifiers."""
import json
import re
import time
from urllib import request

from popot_agents.artifacts import MAX_ARTIFACTS
from popot_agents.prompts import render_prompt
from popot_agents.tools import ToolInputError
from . import model_transport
from .user_input import question_tool
from .verification import pull_request_candidates


class ContractError(ValueError):
    """No executable acceptance contract was obtained."""

    @property
    def offline(self):
        return isinstance(self.__cause__, model_transport._NetworkOffline)

    @property
    def rate_limited(self):
        return getattr(self.__cause__, 'http_status', None) == 429

    @property
    def transport_failure(self):
        return isinstance(self.__cause__, (OSError, model_transport._ModelRequestError))


def rate_limit_result(checkpoint):
    detail = 'Model endpoint returned HTTP 429 during task interpretation.'
    outcome = {'status': 'blocked', 'reason': 'model_rate_limited',
               'remaining_work': ['Resume task interpretation after the provider cooldown.'],
               'errors': [detail], 'evidence': []}
    if artifacts := checkpoint.get('outcome', {}).get('artifacts'):
        outcome['artifacts'] = artifacts
    return {'answer': detail, 'outcome': outcome}


def answer_texts(answers):
    # Only the user's answer can supply identifiers, never the agent's question.
    return [a['answer'] for a in answers if isinstance(a, dict) and isinstance(a.get('answer'), str)]


_PATH = re.compile(r'(?<![\w/.-])(?:/workspace/)?artifacts/([a-zA-Z0-9][a-zA-Z0-9._-]{0,199})(?![\w./-])')


def _readiness(target, value, assessment_roles):
    if value is None:
        return None
    if (not target or not isinstance(value, dict) or set(value) - {'readiness_only', 'assessment_role', 'require_gitguardian'} != {
            'mode', 'coverage_scope', 'minimum_coverage', 'issues'}
            or type(value.get('require_gitguardian', False)) is not bool
            or type(value.get('readiness_only', False)) is not bool
            or ('assessment_role' in value and (
                not value.get('readiness_only') or value['assessment_role'] not in assessment_roles))):
        raise ContractError('Invalid PR criteria')
    scope, minimum = value['coverage_scope'], value['minimum_coverage']
    if (value['mode'] not in ('repair', 'assess') or type(value['issues']) is not bool
            or scope not in ('patch', 'project', 'none', 'unspecified')
            or type(minimum) not in (int, float) or not 0 <= minimum <= 100
            or (scope == 'none' and minimum != 0)):
        raise ContractError('Invalid PR criteria')
    return {**target, 'coverage_scope': scope, 'minimum_coverage': minimum,
            'issues': value['issues'], 'repair': value['mode'] == 'repair',
            **({'require_gitguardian': True} if value.get('require_gitguardian') else {}),
            **({'readiness_only': True} if value.get('readiness_only') else {}),
            **({'assessment_role': value['assessment_role']} if 'assessment_role' in value else {})}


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


def _clarification(result, context, answers):
    questions = result.get('questions')
    if (not context or set(result) != {'status', 'questions'}
            or not isinstance(questions, list) or not 1 <= len(questions) <= 5):
        raise ContractError('Invalid clarification request')
    pending = []
    ask = question_tool({**context, 'user_answers': answers}, pending)['call']
    for item in questions:
        if not isinstance(item, dict):
            raise ContractError('Invalid clarification question')
        try:
            ask(item)
        except ToolInputError as exc:
            raise ContractError('Invalid clarification question') from exc
    if not pending:
        raise ContractError('Clarification already answered')
    return {'clarification_required': pending}


def _selected_target(result, candidates, target):
    if not isinstance(result, dict) or set(result) != {'pr', 'artifacts'}:
        raise ContractError('Invalid task criteria')
    if len(candidates) > 1 and isinstance(result['pr'], dict):
        index = result['pr'].pop('target_index', None)
        if type(index) is not int or not 0 <= index < len(candidates):
            raise ContractError('Select a supplied pull request by target_index')
        target = candidates[index]
    return target


def interpret(texts, complete, *, artifacts_only=False, answers=(), clarification_context=None, assessment_roles=()):
    supplied = [*texts, *answer_texts(answers)]
    candidates = [] if artifacts_only else pull_request_candidates(
        [{'role': 'user', 'content': t} for t in supplied])
    target = candidates[0] if len(candidates) == 1 else None
    names = {path for text in supplied for path in _PATH.findall(text)}
    names.update({path.removesuffix('.') for path in names})
    if artifacts_only:
        clarification_context = None
    # Unbound tasks start directly with the worker's normal tool set, including ask_user.
    if not names and not (target or (candidates and clarification_context)):
        return {'pr_requirements': None, 'artifact_requirements': {}}
    data = {'instructions': texts, 'answers': answers, 'pull_request': target, 'artifact_names': sorted(names),
            'can_clarify': bool(clarification_context)}
    if candidates and assessment_roles:
        data['assessment_roles'] = assessment_roles
    if len(candidates) > 1:
        data['pull_request_candidates'] = candidates
    messages = [{'role': 'system', 'content': render_prompt('workflow/task_contract')},
                {'role': 'user', 'content': json.dumps(data, ensure_ascii=False)}]
    try:
        result = json.loads(complete(messages))
    except (TypeError, ValueError, KeyError, IndexError, OSError, model_transport._ModelRequestError) as exc:
        raise ContractError('Task criteria unavailable. No action taken.') from exc
    if isinstance(result, dict) and result.get('status') == 'clarification_required':
        return _clarification(result, clarification_context, answers)
    target = _selected_target(result, candidates, target)
    return {'pr_requirements': _readiness(target, result['pr'], assessment_roles),
            'artifact_requirements': _artifacts(result['artifacts'], names, supplied)}


def model_contract(texts, *, base_url, model, headers, timeout, parameters, **options):
    deadline = time.monotonic() + (timeout or 0)
    correction = None

    def complete(messages):
        if time.monotonic() >= deadline:
            raise ContractError('No time left for task interpretation')
        if correction:
            messages.append({'role': 'system', 'content': render_prompt('workflow/contract_retry', error=correction)})
        payload = {**parameters, 'model': model, 'messages': messages, 'stream': False,
                   'tool_choice': 'none', 'response_format': {'type': 'json_object'}}
        call = request.Request(base_url + '/chat/completions', data=json.dumps(payload).encode(),
                               headers=headers)
        result = model_transport._model_request(call, round_number=0, messages=messages, schemas=[],
            remaining_seconds=lambda: deadline - time.monotonic(), model=model)
        return result['choices'][0]['message']['content']
    try:
        return interpret(texts, complete, **options)
    except ContractError as exc:
        if exc.transport_failure or time.monotonic() >= deadline:
            raise
        correction = str(exc)
    return interpret(texts, complete, **options)
