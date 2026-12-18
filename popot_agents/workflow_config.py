"""Shared autonomous workflow policy for API and MCP entry points."""
from popot_agents.runtime_config import RUNTIME, validate_workflow_policy


def validate_policy(policy):
    return validate_workflow_policy(policy, RUNTIME['timeouts']['max_turn_seconds'])


INPUT_REASONS = {'user_input_required', 'publication_approval_required'}


POLICY = RUNTIME['workflow']


def worker_turn_seconds(timeout):
    margin = min(RUNTIME['timeouts']['turn_response_margin_seconds'], timeout / 2)
    return min(timeout, max(RUNTIME['timeouts']['min_turn_seconds'], timeout - margin))


def final_answer_reserve(turn_seconds):
    return min(RUNTIME['model']['final_answer_reserve_seconds'],
               turn_seconds / RUNTIME['model']['final_answer_reserve_divisor'])


def tool_round_threshold(turn_seconds, final_reserve):
    return final_reserve + min(30, turn_seconds / 2) if final_reserve else 0


def repository_handoff_reserve(remaining):
    return min(RUNTIME['timeouts']['file_action_seconds'], max(0, remaining) / 10)


def role_policy(role_config, defaults=None, *, stored=False):
    """Every role coordinates; only limits may be overridden per role."""
    if role_config is None:
        return None
    settings = role_config.get('coordination', {})
    defaults = POLICY if defaults is None else defaults
    if stored and isinstance(settings, dict):
        settings = {key: value for key, value in settings.items() if key != 'enabled'}
    overrides = set(defaults) - {'max_concurrent'}
    if not isinstance(settings, dict) or set(settings) - overrides:
        raise ValueError('coordination must contain only workflow task limits')
    return validate_policy({**defaults, **settings})
