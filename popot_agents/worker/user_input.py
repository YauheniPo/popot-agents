"""Collect decisions for a durable AX pause without granting tool permissions."""
import json
import uuid

from popot_agents.progress import redact_text
from popot_agents.tools import ToolInputError


SCHEMA = {'type': 'function', 'function': {
    'name': 'ask_user',
    'description': 'Pause for a decision only the user can make. Finish independent work first. '
                   'Ask in the user language, explain the tradeoff, and optionally offer choices. '
                   'Use one call per question in a batch without other tools. Never ask for secrets. '
                   'Use the publication tool for publication approval. Do not repeat answered questions.',
    'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['question'],
                   'properties': {'question': {'type': 'string', 'maxLength': 1000},
                                  'options': {'type': 'array', 'maxItems': 8,
                                              'items': {'type': 'string', 'maxLength': 240}}}}}}


def _text(value, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ToolInputError(f'Provide nonempty text up to {limit} characters.')
    return redact_text(' '.join(value.split()))


def question_tool(context, pending):
    def ask(arguments, **kwargs):
        options = arguments.get('options', [])
        if set(arguments) - {'question', 'options'} or not isinstance(options, list) or len(options) > 8:
            raise ToolInputError('Supply a question and at most eight options.')
        question = _text(arguments.get('question'), 1000)
        choices = [_text(value, 240) for value in options]
        if len(set(choices)) != len(choices):
            raise ToolInputError('Use distinct choices.')
        for item in context.get('user_answers', []):
            if item['question'].casefold() == question.casefold():
                return json.dumps({'already_answered': True, 'answer': item['answer']}, ensure_ascii=False)
        if not any(item['question'].casefold() == question.casefold() for item in pending):
            if len(pending) >= 5:
                raise ToolInputError('Ask at most five questions at once.')
            pending.append({'id': uuid.uuid4().hex, 'requester': context['session_id'],
                            'role': context['role'], 'question': question, 'options': choices})
        return json.dumps({'status': 'waiting_for_user'})

    return {'schema': SCHEMA, 'call': ask}
