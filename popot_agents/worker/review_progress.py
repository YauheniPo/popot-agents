"""Keep optional, model-reported review progress alongside tool evidence."""

import json

from popot_agents.prompts import render_prompt
from popot_agents.tools import ToolInputError


NAME = 'review_checkpoint'
INTERVAL = 6
FIELD_EXAMPLES = {'covered_files': 'tests/test_api.py', 'decisions': 'Keep the existing API',
                 'remaining_work': 'Verify CI'}
FIELDS = tuple(FIELD_EXAMPLES)
MAX_ITEMS = 100
MAX_ITEM_LENGTH = 2000
SCHEMA = {'type': 'function', 'function': {
    'name': NAME,
    'description': render_prompt('review/tool'),
    'parameters': {'type': 'object', 'properties': {
        key: {'type': 'array', 'maxItems': MAX_ITEMS,
              'items': {'type': 'string', 'minLength': 1, 'maxLength': MAX_ITEM_LENGTH}} for key in FIELDS},
        'required': list(FIELDS), 'additionalProperties': False}}}


def _validate_checkpoint_field(arguments, key):
    example = f'Example: {json.dumps({key: [FIELD_EXAMPLES[key]]})}.'
    if key not in arguments:
        raise ToolInputError(f'Checkpoint {key} is missing. {example}')
    items = arguments[key]
    if not isinstance(items, list):
        raise ToolInputError(f'Checkpoint {key} must be an array of strings. {example}')
    if len(items) > MAX_ITEMS:
        raise ToolInputError(f'Checkpoint {key} has too many items. Supply at most {MAX_ITEMS}. {example}')
    for index, item in enumerate(items):
        if not isinstance(item, str) or not item.strip() or len(item) > MAX_ITEM_LENGTH:
            raise ToolInputError(f'Checkpoint {key}[{index}] must be a nonempty string of '
                                 f'at most {MAX_ITEM_LENGTH} characters.')


def _decode_covered_files(value):
    # Some review calls encode one or more JSON arrays as a string.
    decoder = json.JSONDecoder()
    items = []
    remaining = value.strip()
    if not remaining:
        return value
    while remaining:
        try:
            batch, end = decoder.raw_decode(remaining)
        except (json.JSONDecodeError, RecursionError):
            return value
        if not isinstance(batch, list):
            return value
        items.extend(batch)
        if len(items) > MAX_ITEMS:
            return items
        remaining = remaining[end:].lstrip()
    return items


class ReviewProgress:
    def __init__(self, previous=None):
        self.snapshot = previous
        self.rounds = 0
        # A resumed task may contain a new user requirement; retain decisions,
        # but do not let a previous completion prevent new work.
        self.finished = False

    @property
    def due(self):
        return self.rounds > 0 and self.rounds % INTERVAL == 0

    def record(self, arguments, *, timeout_seconds, call_id):
        covered_files = arguments.get('covered_files')
        if isinstance(covered_files, str):
            arguments = {**arguments, 'covered_files': _decode_covered_files(covered_files)}
        if isinstance(arguments.get('decisions'), str):
            arguments = {**arguments, 'decisions': [arguments['decisions']]}
        for key in FIELDS:
            _validate_checkpoint_field(arguments, key)
        if arguments.keys() - set(FIELDS):
            raise ToolInputError('Checkpoint accepts only covered_files, decisions and remaining_work.')
        previous = self.snapshot or {}
        self.snapshot = {key: list(dict.fromkeys([
            *(previous.get(key, []) if key != 'remaining_work' else []),
            *(item.strip() for item in arguments[key])])) for key in FIELDS}
        self.rounds = 0
        self.finished = not self.snapshot['remaining_work']
        return json.dumps({'reported_progress': self.snapshot, 'tool_work_finished': self.finished,
                           'notice': 'Model-reported progress, not independent proof of completion.'})

    def focus(self):
        return (render_prompt('review/focus') + '\n'
                + json.dumps(self.snapshot, ensure_ascii=False))
