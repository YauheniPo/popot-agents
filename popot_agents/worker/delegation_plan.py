"""Compile a planner's dependency graph into ordinary, policy-checked delegations."""
import json
import re
from graphlib import CycleError, TopologicalSorter

from popot_agents.tools import ToolInputError
from .delegation_policy import WORK_KEY_PATTERN


def plan_schema(roles, limit):
    key = {'type': 'string', 'pattern': WORK_KEY_PATTERN}
    step = {'type': 'object', 'additionalProperties': False, 'required': ['role', 'task', 'work_key'],
            'properties': {
                'role': {'type': 'string', 'enum': roles},
                'task': {'type': 'string', 'minLength': 1},
                'work_key': key,
                'after': {'type': 'array', 'items': key, 'uniqueItems': True,
                          'description': 'Keys of steps whose successful results are required.'},
                'revision': {'type': 'string', 'pattern': '^[0-9a-fA-F]{40}$'}}}
    return {'type': 'function', 'function': {
        'name': 'delegate_plan',
        'description': 'Submit independent new subtasks together, then wait. Use alone. '
                       'AX schedules steps as prerequisites finish. Use delegate_task for continuations.',
        'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['steps'],
                       'properties': {'steps': {'type': 'array', 'minItems': 2, 'maxItems': limit, 'items': step}}}}}


class DelegationPlan:
    def __init__(self, call, roles, limit):  # NOSONAR (S3776)
        try:
            args = json.loads(call['function']['arguments'])
        except (KeyError, TypeError, ValueError):
            raise ToolInputError('delegate_plan requires a JSON object with steps') from None
        if not isinstance(args, dict) or set(args) != {'steps'} or not isinstance(args['steps'], list) or not (
                2 <= len(args['steps']) <= limit):
            raise ToolInputError(f'delegate_plan requires 2 to {limit} steps')
        self.steps = {}
        self.sessions = {}
        for step in args['steps']:
            if not isinstance(step, dict) or set(step) - {'role', 'task', 'work_key', 'after', 'revision'}:
                raise ToolInputError('Use only role, task, work_key, after and revision in a plan step')
            key = step.get('work_key')
            if not isinstance(key, str) or not re.fullmatch(WORK_KEY_PATTERN, key) or key in self.steps:
                raise ToolInputError('Each step requires a distinct valid work_key')
            if step.get('role') not in roles or not isinstance(step.get('task'), str) or not step['task'].strip():
                raise ToolInputError('Each step requires an available role and nonempty task')
            if 'revision' in step and (not isinstance(step['revision'], str)
                                       or not re.fullmatch('[a-fA-F0-9]{40}', step['revision'])):
                raise ToolInputError('revision must be a full commit SHA')
            self.steps[key] = step
        graph = TopologicalSorter()
        for key, step in self.steps.items():
            after = step.get('after', [])
            if (not isinstance(after, list) or any(not isinstance(k, str) or k not in self.steps for k in after)
                    or len(set(after)) != len(after)):
                raise ToolInputError('after must list distinct work keys from this plan')
            graph.add(key, *after)
        try:
            order = list(graph.static_order())
        except CycleError:
            raise ToolInputError('Plan dependencies contain a cycle') from None
        self.calls = [{'id': f"{call['id']}_{i}", 'type': 'function', 'function': {
            'name': 'delegate_task', 'arguments': json.dumps({**step, 'stage': 'subtask'}, ensure_ascii=False)}}
            for i, step in enumerate(self.steps[k] for k in order)]

    def resolve(self, arguments):
        after = arguments.pop('after', [])
        if after:
            if any(k not in self.sessions for k in after):
                raise ToolInputError('Skipped step because a prerequisite was not submitted')
            arguments['depends_on'] = [self.sessions[k] for k in after]

    def record(self, key, output):
        try:
            result = json.loads(output)
        except (TypeError, ValueError):
            return
        if not isinstance(result, dict) or result.get('isError'):
            return
        sid = result.get('sessionId')
        if isinstance(sid, str) and re.fullmatch('[a-f0-9]{16}', sid) and (
                result.get('pending') or (result.get('outcome') or {}).get('status') == 'completed'):
            self.sessions[key] = sid
