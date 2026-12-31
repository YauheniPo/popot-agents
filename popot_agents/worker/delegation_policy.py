"""Guide model-selected delegation using user context and available capabilities."""

import json
import os
import re

from popot_agents.child_results import completed_answer as completed_answer  # Compatibility import for existing callers.
from popot_agents.prompts import render_prompt
from popot_agents.runtime_config import RUNTIME
from popot_agents.tools import ToolInputError
from popot_agents.work_evidence import executed_commands
from .turn_memory import scrub


WORK_KEY_PATTERN = r'^[A-Za-z0-9_-]{1,64}$'


INTEGRATION_OWNER = {
    'type': 'boolean',
    'description': 'Set true on one backend or frontend subtask to integrate and own authorized publication. '
                   'Omit for independent work. Only the verification owner can assign this responsibility.',
}


def validate_integration_owner(arguments):
    claim = arguments.get('integration_owner', False)
    if not isinstance(claim, bool) or claim and (arguments.get('stage', 'subtask') != 'subtask'
            or arguments.get('role') not in ('backend_engineer', 'frontend_engineer')):
        raise ToolInputError('Use integration_owner=true only on one backend or frontend subtask')


def take_work_identity(arguments):  # NOSONAR (S8495)
    """Keep the caller's work key in the parent checkpoint, outside the child API."""
    consultation = arguments.get('stage') == 'consultation'
    if 'work_key' in arguments:
        key = arguments.pop('work_key')
        if not isinstance(key, str) or not re.fullmatch(WORK_KEY_PATTERN, key):
            raise ToolInputError('work_key requires 1-64 letters, digits, underscores or hyphens')
    elif consultation:
        key = ''  # Match unkeyed advice only by the exact assignment.
    else:
        return None
    scope = [arguments.get('scope', 'subtask'), str(arguments.get('revision', '')).lower(),
             arguments.get('depends_on'), arguments.get('repository_path')]
    if consultation:
        scope.append('consultation')
    return key, json.dumps(scope)


def pending_assignment(arguments, identity, children):
    task = arguments.get('task')
    if ('session_id' in arguments or 'replaces_session_id' in arguments
            or not isinstance(task, str) or not task.strip()):
        return None
    if not identity and (arguments.get('scope', 'subtask') != 'subtask'
                         or {'depends_on', 'repository_path'} & arguments.keys()):
        return None
    return _pending_child(arguments, task.strip(), identity, children)


def _pending_child(arguments, task, identity, children):
    scoped = bool(identity and identity[0])
    expected = identity or ()
    for key, child in children.items():
        if key[0] != arguments['role'] or not child.get('pending') or key[2:] != expected:
            continue
        if 'revision' in arguments and str(arguments['revision']).lower() != child.get('target_revision'):
            continue
        if scoped or key[1] == task:
            return child
    return None


class DelegationContextError(ToolInputError):
    code = 'delegation_context_limit'
    retryable = False


_GIT_OPERANDS = {'-c', '-C', '--git-dir', '--work-tree', '--namespace', '--super-prefix', '--config-env'}
_GH_OPERANDS = {'-R', '--repo', '--hostname'}
_GIT_GLOBAL_FLAGS = {'--no-pager', '-P', '--paginate', '-p', '--bare', '--no-replace-objects',
                     '--literal-pathspecs', '--glob-pathspecs', '--noglob-pathspecs',
                     '--icase-pathspecs', '--no-optional-locks', '--no-lazy-fetch'}


def _publication_command(words):
    """Identify git/gh writes after global options, never from argument text."""
    program = os.path.basename(words[0])
    rest = _after_global_options(program, words[1:])
    if rest is None:
        return None
    if program == 'git' and rest and rest[0] in {'commit', 'commit-tree', 'push'}:
        return rest[0]
    if program == 'gh' and rest[:2] in [['pr', 'create'], ['pr', 'merge']]:
        return 'push'
    return None


def _after_global_options(program, rest):
    """Words after the interpreter's global options, or None for an unknown option."""
    operands = _GIT_OPERANDS if program == 'git' else _GH_OPERANDS
    while rest and rest[0].startswith('-'):
        rest = _global_option_step(program, rest, operands)
        if rest is None:
            return None
    return rest


def _global_option_step(program, rest, operands):
    """Consume one git/gh global option, or report that it is unknown."""
    option, separator, _ = rest[0].partition('=')
    if option in operands:
        return rest[1 if separator else 2:]
    if program == 'git' and (rest[0] in _GIT_GLOBAL_FLAGS or separator and option == '--exec-path'
                             or rest[0][:2] in {'-c', '-C'} and len(rest[0]) > 2):
        return rest[1:]
    if program == 'gh' and rest[0].startswith('-R') and len(rest[0]) > 2:
        return rest[1:]
    return None


def check_publication_owner(name, arguments, context, *, needs_readback=False):
    """Coordinate branch publication; role credentials remain the security boundary."""
    writes = ({_publication_command(words) for words in executed_commands(arguments.get('command'))}
              if name == 'bash' else set())
    if context and context.get('role') == 'code_reviewer':
        if writes & {'commit', 'commit-tree'}:
            raise ToolInputError('The code reviewer cannot create commits; delegate authorized fixes to backend_engineer.')
    branch_write = name.rsplit('__',1)[-1] in {
        'push_files','create_or_update_file','delete_file','create_branch',
        'create_pull_request','merge_pull_request','update_pull_request_branch'}
    if name == 'bash':
        branch_write = 'push' in writes
    if branch_write and needs_readback:
        raise ToolInputError('Recovery requires a fresh read of the requested PR head before publication. '
                             'Use pull_request_read with method=get or report the blocker.')
    if context is None or 'publication_owner' not in context or context.get('publication_owner') == context.get('session_id'):
        return
    if branch_write:
        raise ToolInputError('Branch publication belongs to integration owner '+
            str(context.get('publication_owner') or 'not assigned')+
            '; return commits or patches and check evidence for integration. Original authorization still applies.')


def publication_policy(role_config):
    instructions = role_config.get('instructions', '')
    marker = 'Repository publication policy:'
    if marker not in instructions:
        return ''
    policy = instructions.split(marker, 1)[1].split('# Selected skill references', 1)[0]
    return marker + ' ' + policy.split('Runtime manages Cognee memory;', 1)[0].strip()


def verification_allows_role(role, owns_verification):
    return owns_verification or role not in {'code_reviewer', 'qa_engineer'}


def available_roles(extra_tools: dict) -> list[str]:
    tool = extra_tools.get('delegate_task', {})
    return tool.get('schema', {}).get('function', {}).get('parameters', {}).get(
        'properties', {}).get('role', {}).get('enum', [])


def delegation_instructions(role_config: dict, extra_tools: dict) -> str:
    roles = available_roles(extra_tools)
    if not roles:
        return ''
    role = role_config.get('name', role_config.get('_ax_role', 'the parent agent'))
    review_routing = ''
    if role == 'code_reviewer':
        review_routing = render_prompt('delegation/reviewer')
    elif role == 'qa_engineer':
        review_routing = render_prompt('delegation/qa')
    elif role == 'security_engineer':
        review_routing = render_prompt('delegation/security')
    elif 'code_reviewer' in roles:
        review_routing = render_prompt('delegation/review_routing')
    return render_prompt('delegation/instructions', role=role, review_routing=review_routing)


def _previous_attempt_context(previous_attempt):
    report = {key: value for key, value in previous_attempt.items()
              if key not in {'previous_failure', 'previous_recovery_receipts', 'observations', 'artifacts'}}
    if isinstance(report.get('outcome'), dict):
        report['outcome'] = {key: value for key, value in report['outcome'].items()
                             if key not in {'artifacts', 'checks'}}
    return render_prompt('delegation/previous_attempt') + '\n' + json.dumps(report, ensure_ascii=False)


def handoff_task(task: str, messages: list[dict], role_config: dict, *, previous_attempt=None, checks=()) -> str:
    """Carry user authority independently of what the parent model remembered to pass."""
    context = [{'role': m['role'], 'content': scrub(m['content'])}
               for m in messages if m.get('role') in {'user', 'assigning_agent'}]
    previous_answer = next((m['content'] for m in reversed(messages)
                            if m.get('role') == 'assistant'), None)
    latest_user = next((m['content'] for m in reversed(messages) if m.get('role') == 'user'), '')
    handoff = (render_prompt('delegation/latest_request')
               if task == latest_user else scrub(task))
    # Persisted conversation contains original user requests and prior answers, not tool evidence.
    def render(items, assignment):
        return render_prompt('delegation/handoff', handoff=assignment,
                             context=json.dumps(items, ensure_ascii=False)) + '\n' + publication_policy(role_config)
    content = render(context, handoff)
    limit = RUNTIME['limits']['message_chars']
    if len(content) > limit:
        raise DelegationContextError('Delegation authorization and assignment exceed the message limit. '
            'This cannot be retried by shrinking an optional prior answer; preserve restrictions and restructure the input.')
    optional = []
    if previous_attempt:
        optional.append(_previous_attempt_context(previous_attempt))
    if checks:
        optional.append('Matching tool-observed checks (reported observations; verify provenance, '
                        'scope and dirty working tree before reuse; parent-local artifacts are not shared):\n'
                        + json.dumps(checks[-4:], ensure_ascii=False))
    for section in optional:
        assignment = handoff + '\n\n' + scrub(section)
        candidate = render(context, assignment)
        if len(candidate) <= limit:
            content, handoff = candidate, assignment
    # Prior model prose is optional context, never authority. Fit its JSON
    # escaping within the remaining budget rather than displacing user scope.
    if previous_answer:
        text = scrub(previous_answer)[:8000]
        while text:
            candidate = render([*context, {'role':'assistant', 'content':text,
                'note':'Unverified prior answer; explicitly shortened to fit the context budget.'}], handoff)
            if len(candidate) <= limit:
                content = candidate
                break
            text = text[:max(0, len(text)-(len(candidate)-limit))]
    return content
