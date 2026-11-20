"""Bound review work between explicit, model-reported progress checkpoints."""

import json

from popot_agents.prompts import render_prompt
from popot_agents.tools import ToolInputError


NAME = 'review_checkpoint'
INTERVAL = 6
FIELDS = ('covered_files', 'decisions', 'remaining_work')
MAX_ITEMS = 100
MAX_ITEM_LENGTH = 2000
SCHEMA = {'type': 'function', 'function': {
    'name': NAME,
    'description': render_prompt('review/tool'),
    'parameters': {'type': 'object', 'properties': {
        key: {'type': 'array', 'maxItems': MAX_ITEMS,
              'items': {'type': 'string', 'minLength': 1, 'maxLength': MAX_ITEM_LENGTH}} for key in FIELDS},
        'required': list(FIELDS), 'additionalProperties': False}}}


class ReviewProgress:
    def __init__(self, previous=None):
        self.snapshot = previous
        self.rounds = 0
        # A resumed task may contain a new user requirement; retain decisions,
        # but do not let a previous completion prevent new work.
        self.finished = False

    @property
    def due(self):
        return self.rounds >= INTERVAL

    def record(self, arguments, *, timeout_seconds, call_id):
        if isinstance(arguments.get('decisions'), str):
            arguments = {**arguments, 'decisions': [arguments['decisions']]}
        for key in FIELDS:
            items = arguments.get(key)
            if not isinstance(items, list) or len(items) > MAX_ITEMS:
                raise ToolInputError(f'Checkpoint {key} must be an array of at most {MAX_ITEMS} strings.')
            for index, item in enumerate(items):
                if not isinstance(item, str) or not item.strip() or len(item) > MAX_ITEM_LENGTH:
                    raise ToolInputError(f'Checkpoint {key}[{index}] must be a nonempty string of '
                                         f'at most {MAX_ITEM_LENGTH} characters.')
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
