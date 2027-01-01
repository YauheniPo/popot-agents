"""Compile a planner's dependency graph into ordinary, policy-checked delegations."""
import json
import re
from graphlib import CycleError, TopologicalSorter

from popot_agents.tools import ToolInputError
from .delegation_policy import INTEGRATION_OWNER, STAGE_DESCRIPTION, WORK_KEY_PATTERN, validate_integration_owner


def plan_schema(roles, limit, *, can_assign=True, can_assess=False):
    stages = ['subtask', 'consultation']
    if can_assess:
        stages.append('pr_readiness')
    key = {'type': 'string', 'pattern': WORK_KEY_PATTERN}
    step = {'type': 'object', 'additionalProperties': False, 'required': ['role', 'task', 'work_key'],
            'properties': {
                'role': {'type': 'string', 'enum': roles},
                'task': {'type': 'string', 'minLength': 1},
                'work_key': key,
                **({'integration_owner': INTEGRATION_OWNER}
                   if can_assign and {'backend_engineer', 'frontend_engineer'} & set(roles) else {}),
                'stage': {'type': 'string', 'enum': stages, 'description': STAGE_DESCRIPTION},
                'after': {'type': 'array', 'items': key, 'uniqueItems': True,
                          'description': 'Keys of steps whose successful results are required.'},
                'revision': {'type': 'string', 'pattern': '^[0-9a-fA-F]{40}$'}}}
    return {'type': 'function', 'function': {
        'name': 'delegate_plan',
        'description': 'Submit independent new subtasks together. Use alone. '
                       'AX schedules steps as prerequisites finish. Use delegate_task for continuations.',
        'parameters': {'type': 'object', 'additionalProperties': False, 'required': ['steps'],
                       'properties': {'steps': {'type': 'array', 'minItems': 2, 'maxItems': limit, 'items': step},
                                      'wait_for': {'type': 'string', 'enum': ['all', 'any', 'none'],
                                                   'description': 'Wait for all (default), the first result, or '
                                                                  'continue independent work and await_tasks later.'}}}}}


class DelegationPlan:
    def __init__(self, call, roles, limit, *, can_assign=True, can_assess=False):  # NOSONAR (S3776)
        try:
            args = json.loads(call['function']['arguments'])
        except (KeyError, TypeError, ValueError):
            raise ToolInputError('delegate_plan requires a JSON object with steps') from None
        if not isinstance(args, dict) or set(args) - {'steps', 'wait_for'} or not isinstance(args.get('steps'), list) or not (
                2 <= len(args['steps']) <= limit):
            raise ToolInputError(f'delegate_plan requires 2 to {limit} steps')
        self.wait_for = args.get('wait_for', 'all')
        if self.wait_for not in ('all', 'any', 'none'):
            raise ToolInputError('wait_for must be all, any or none')
        self.steps = {}
        self.sessions = {}
        for step in args['steps']:
            if not isinstance(step, dict) or set(step) - {'role', 'task', 'work_key', 'after', 'revision', 'stage', 'integration_owner'}:
                raise ToolInputError('Use only role, task, work_key, after, stage, integration_owner and revision in a plan step')
            validate_integration_owner(step)
            if step.get('integration_owner') and not can_assign:
                raise ToolInputError('Only the verification owner can assign integration_owner')
            if step.get('stage') == 'pr_readiness' and not can_assess:
                raise ToolInputError('PR assessment requires an assigned PR with known coverage scope')
            if step.get('stage', 'subtask') not in ('subtask', 'consultation', 'pr_readiness') or (
                    step.get('stage') == 'consultation' and step.get('role') not in ('backend_engineer', 'frontend_engineer')):
                raise ToolInputError('Use consultation for backend/frontend advice only')
            key = step.get('work_key')
            if not isinstance(key, str) or not re.fullmatch(WORK_KEY_PATTERN, key) or key in self.steps:
                raise ToolInputError('Each step requires a distinct valid work_key')
            if step.get('role') not in roles or not isinstance(step.get('task'), str) or not step['task'].strip():
                raise ToolInputError('Each step requires an available role and nonempty task')
            if 'revision' in step and (not isinstance(step['revision'], str)
                                       or not re.fullmatch('[a-fA-F0-9]{40}', step['revision'])):
                raise ToolInputError('revision must be a full commit SHA')
            self.steps[key] = step
        if sum(step.get('integration_owner', False) for step in self.steps.values()) > 1:
            raise ToolInputError('Select at most one integration_owner per plan')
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
            'name': 'delegate_task', 'arguments': json.dumps({'stage': 'subtask', **step}, ensure_ascii=False)}}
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
