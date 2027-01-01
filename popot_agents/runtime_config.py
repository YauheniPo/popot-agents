"""Load shared, non-secret runtime settings for every service image."""

import json
import re
import math
import os
from pathlib import Path

from popot_agents.role_env import validate_role_env_names


DEFAULT_PATH = Path(__file__).resolve().parents[1] / "config" / "runtime.json"
GIT_CHECKS_PATH = DEFAULT_PATH.with_name("git_checks.json")
MEMORY_PATH = Path(__file__).resolve().parents[1] / "memory" / "config.json"
RECALL_MODES = ('CHUNKS', 'GRAPH_COMPLETION', 'HYBRID')
MEMORY_FIELDS = {"summary_attempts", "summary_max_tokens", "summary_retry_max_tokens", "recall_top_k",
                 "task_chars", "query_chars", "chunk_chars", "context_chars", "answer_chars",
                 "max_memories", "text_chars", "quote_chars", "trace_tool_limit"}
MEMORY_TIMEOUTS = {"memory_request_seconds", "memory_recall_seconds", "memory_session_start_seconds",
                   "memory_session_finish_seconds", "memory_summary_seconds", "memory_capture_min_seconds",
                   "memory_capture_margin_seconds", "memory_recall_min_seconds", "memory_tool_request_seconds",
                   "memory_skill_import_seconds"}
FIELDS = {
    "sessions": {"default_idle_seconds", "retention_days", "prune_interval_seconds"},
    "timeouts": {"model_request_seconds", "mcp_discovery_seconds", "mcp_tool_seconds",
                 "mcp_http_seconds", "mcp_sse_read_seconds",
                 "mcp_upstream_seconds", "network_wait_seconds", "tool_command_seconds", "git_clone_seconds",
                 "file_action_seconds", "file_download_seconds", "postgres_connect_seconds",
                 "turn_seconds", "max_turn_seconds", "min_turn_seconds", "turn_response_margin_seconds"},
    "workflow": {"max_turns", "total_seconds", "turn_seconds", "max_no_progress", "max_concurrent", "verification_reserve_seconds", "max_child_recoveries"},
    "mcp": {"discovery_attempts", "discovery_backoff_seconds", "default_role"},
    "limits": {"request_bytes", "message_chars", "history_bytes", "socket_message_bytes", "tool_output_chars",
               "write_file_bytes", "download_bytes", "skill_prompt_bytes", "artifact_bytes",
               "tool_evidence_chars", "tool_evidence_count"},
    "logging": {"mcp_body_max_bytes"},
    "model": {"default_max_tool_rounds", "request_retries", "request_retry_window_seconds", "temperature", "max_tokens", "final_answer_reserve_seconds", "final_answer_reserve_divisor", "max_tool_rounds", "context_tool_budget_chars", "context_recent_tool_results"},
}


def load_git_checks(names: list[str]) -> dict:
    """Resolve checks only from trusted deployment configuration, never the checkout."""
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names) or len(set(names)) != len(names):
        raise ValueError('git_checks must be a list of unique profile names')
    if not names:
        return {}
    profiles = json.loads(GIT_CHECKS_PATH.read_text(encoding='utf-8'))
    if not isinstance(profiles, dict) or set(names) - profiles.keys():
        raise ValueError('git_checks contains unknown profiles')
    for name in names:
        _validate_git_check(name, profiles[name])
    return {name: profiles[name] for name in names}


def _validate_check_paths(name, profile):
    for field in ('files', 'npm_ci'):
        paths = profile.get(field, [] if field == 'npm_ci' else None)
        if not isinstance(paths, list) or (field == 'files' and not paths) or any(
                not isinstance(path, str) or not path or Path(path).is_absolute()
                or '..' in Path(path).parts or '\0' in path for path in paths):
            raise ValueError(f'Invalid git_checks {field} for {name}')


def _validate_git_check(name, profile):
    stages = {'before_commit', 'before_push'}
    if (not isinstance(profile, dict) or not stages.intersection(profile)
            or set(profile) - stages - {'files', 'npm_ci'}):
        raise ValueError(f'Invalid git_checks profile {name}')
    _validate_check_paths(name, profile)
    for stage in stages.intersection(profile):
        options = profile[stage]
        argv = options.get('command') if isinstance(options, dict) else None
        if (not isinstance(argv, list) or not argv or set(options) - {'command', 'postgres'}
                or not all(isinstance(arg, str) and arg.strip() and '\0' not in arg for arg in argv)
                or type(options.get('postgres', False)) is not bool):
            raise ValueError(f'Invalid git_checks command for {name}.{stage}')


def load_memory_config(path: str | Path | None = None) -> dict:
    """Read the agent integration section; Compose validates the service settings."""
    configured = os.getenv("POPOT_MEMORY_CONFIG", MEMORY_PATH)
    config_path = Path(path or configured)
    with config_path.open(encoding="utf-8") as file:
        config = json.load(file)
    settings = config.get('x-agent') if isinstance(config, dict) else None
    return _validate_memory_settings(settings)


def _validate_memory_settings(settings) -> dict:
    if not isinstance(settings, dict) or set(settings) - {'recall_groups'} != MEMORY_FIELDS | {'timeouts', 'recall_mode'}:
        raise ValueError('memory config has invalid x-agent fields')
    _validate_recall_groups(settings.get('recall_groups', []))
    if settings['recall_mode'] not in RECALL_MODES:
        raise ValueError('memory config has invalid recall_mode')
    for key in MEMORY_FIELDS:
        _validate_memory_int_field(key, settings[key])
    _validate_memory_timeouts(settings['timeouts'])
    _validate_memory_limits(settings)
    return settings


def _validate_recall_groups(groups):
    if not isinstance(groups, list):
        raise ValueError('recall_groups must be a list of dataset groups')
    seen = set()
    for group in groups:
        if not isinstance(group, list) or len(group) < 2:
            raise ValueError('recall_groups requires at least two datasets per group')
        for dataset in group:
            if not isinstance(dataset, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', dataset) or dataset in seen:
                raise ValueError('recall_groups requires unique dataset slugs')
            seen.add(dataset)


def _validate_memory_int_field(key, value):
    if type(value) is not int or value <= 0:
        raise ValueError(f'memory config has invalid {key}')


def _validate_memory_timeouts(timeouts):
    if not isinstance(timeouts, dict) or set(timeouts) != MEMORY_TIMEOUTS:
        raise ValueError('memory config has invalid timeouts fields')
    for key, value in timeouts.items():
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f'memory config has invalid timeouts.{key}')
    if timeouts['memory_capture_min_seconds'] <= timeouts['memory_capture_margin_seconds']:
        raise ValueError('memory config memory_capture_min_seconds must exceed memory_capture_margin_seconds')


def _validate_memory_limits(settings):
    if settings['max_memories'] > 5 or settings['trace_tool_limit'] > 200:
        raise ValueError('memory config limits exceed the Cognee session API contract')
    if settings['recall_top_k'] > 20:
        raise ValueError('memory config recall_top_k must not exceed 20')


def validate_harness2_improver(profile: str | None, model: str) -> None:
    if profile != 'ollama_cloud' and model != 'ax-free' and not model.endswith(':free'):
        raise ValueError('Harness2 requires a free model (ax-free or :free) unless '
                         'HARNESS2_IMPROVER_PROFILE=ollama_cloud is explicitly configured')


def validate_model_parameters(parameters: dict, label: str = "model parameters") -> dict:
    if not isinstance(parameters, dict) or set(parameters) - {
            "temperature", "max_tokens", "reasoning", "reasoning_effort", "chat_template_kwargs"}:
        raise ValueError(f"{label} may contain only temperature, max_tokens, reasoning, reasoning_effort and chat_template_kwargs")
    if 'reasoning_effort' in parameters:
        effort = parameters['reasoning_effort']
        if not isinstance(effort, str) or effort not in {'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'}:
            raise ValueError(f'{label}.reasoning_effort must be none, minimal, low, medium, high, xhigh or max')
        if 'reasoning' in parameters:
            raise ValueError(f'{label} must use either reasoning or reasoning_effort, not both')
    if "temperature" in parameters:
        temperature = parameters["temperature"]
        if type(temperature) not in (int, float) or not 0 <= temperature <= 2:
            raise ValueError(f"{label}.temperature must be between 0 and 2")
    max_tokens = parameters.get("max_tokens")
    if "max_tokens" in parameters and (type(max_tokens) is not int or max_tokens <= 0):
        raise ValueError(f"{label}.max_tokens must be positive")
    result = dict(parameters)
    if 'reasoning' in parameters:
        reasoning = parameters['reasoning']
        if not isinstance(reasoning, dict) or set(reasoning) - {'effort', 'max_tokens', 'enabled', 'exclude'}:
            raise ValueError(f'{label}.reasoning must be an object with effort, max_tokens, enabled or exclude')
        if 'effort' in reasoning and 'max_tokens' in reasoning:
            raise ValueError(f'{label}.reasoning must use either effort or max_tokens, not both')
        if 'effort' in reasoning and (not isinstance(reasoning['effort'], str) or
                reasoning['effort'] not in {'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'}):
            raise ValueError(f'{label}.reasoning.effort must be none, minimal, low, medium, high, xhigh or max')
        if 'max_tokens' in reasoning and (type(reasoning['max_tokens']) is not int or reasoning['max_tokens'] <= 0):
            raise ValueError(f'{label}.reasoning.max_tokens must be positive')
        for name in ('enabled', 'exclude'):
            if name in reasoning and type(reasoning[name]) is not bool:
                raise ValueError(f'{label}.reasoning.{name} must be a boolean')
        result['reasoning'] = dict(reasoning)
    if 'chat_template_kwargs' in parameters:
        options = parameters['chat_template_kwargs']
        if not isinstance(options, dict) or set(options) - {'enable_thinking'}:
            raise ValueError(f'{label}.chat_template_kwargs must be an object with enable_thinking')
        if 'enable_thinking' in options and type(options['enable_thinking']) is not bool:
            raise ValueError(f'{label}.chat_template_kwargs.enable_thinking must be a boolean')
        result['chat_template_kwargs'] = dict(options)
    return result


def validate_workflow_policy(policy, max_turn_seconds):
    fields = {'max_turns', 'total_seconds', 'turn_seconds',
              'max_no_progress', 'max_concurrent'}
    if not isinstance(policy, dict) or not fields <= set(policy) or set(policy) - fields - {'verification_reserve_seconds', 'max_child_recoveries'}:
        raise ValueError('workflow config has invalid fields')
    for key in policy:
        if type(policy[key]) is not int or policy[key] <= 0:
            raise ValueError('workflow ' + key + ' must be a positive integer')
    if policy['turn_seconds'] > max_turn_seconds:
        raise ValueError('workflow turn_seconds exceeds the runtime maximum')
    if policy['turn_seconds'] > policy['total_seconds']:
        raise ValueError('workflow turn_seconds exceeds total_seconds')
    return dict(policy)



def _validate_model_field(field, value, settings):
    """Validate the model.* fields with their individual value rules."""
    if field == "model.temperature":
        return value is None or (type(value) in (int, float) and 0 <= value <= 2)
    if field == "model.max_tokens":
        return value is None or (type(value) is int and value > 0)
    if field == "model.default_max_tool_rounds":
        cap = settings["model"]["max_tool_rounds"]
        return type(value) is int and type(cap) is int and 1 <= value <= cap
    if type(value) is not int or value < 0:
        raise ValueError("runtime config model.request_retries must be a non-negative integer "
                         "(0 disables retries)")
    return True


def _validate_field_value(field, value, settings):
    """Validate a single runtime config field value."""
    if field == "mcp.default_role":
        return isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]*", value) is not None
    if field in {"model.temperature", "model.max_tokens",
                 "model.default_max_tool_rounds", "model.request_retries"}:
        return _validate_model_field(field, value, settings)
    if field in {"timeouts.turn_seconds", "timeouts.max_turn_seconds", "timeouts.turn_response_margin_seconds"}:
        return type(value) is int and value > 0
    if field == "timeouts.network_wait_seconds":
        return type(value) is int and 0 < value <= 86400
    if field.split(".")[0] == "timeouts" or field == "mcp.discovery_backoff_seconds":
        return type(value) in (int, float) and math.isfinite(value) and value > 0
    return type(value) is int and value > 0


def load_runtime_config(path: str | Path | None = None) -> dict:
    """Read and validate shared settings; changes take effect on restart."""
    configured = os.getenv("POPOT_RUNTIME_CONFIG", DEFAULT_PATH)
    config_path = Path(path or configured)
    with config_path.open(encoding="utf-8") as file:
        settings = json.load(file)
    if not isinstance(settings, dict) or set(settings) != set(FIELDS) | {"role_env_names"}:
        raise ValueError("runtime config must define sessions, timeouts, mcp, workflow, limits, logging, model and role_env_names")
    try:
        validate_role_env_names(settings["role_env_names"])
    except ValueError as exc:
        raise ValueError("runtime config has invalid role_env_names") from exc
    for section, fields in FIELDS.items():
        values = settings[section]
        if not isinstance(values, dict) or set(values) != fields:
            raise ValueError(f"runtime config has invalid {section} fields")
        for name, value in values.items():
            field = f"{section}.{name}"
            if not _validate_field_value(field, value, settings):
                raise ValueError(f"runtime config has invalid {field}")
    validate_workflow_policy(settings["workflow"], settings["timeouts"]["max_turn_seconds"])
    if settings["limits"]["socket_message_bytes"] <= max(
            settings["limits"]["history_bytes"], settings["limits"]["request_bytes"]) + 1024:
        raise ValueError("runtime config limits.socket_message_bytes must exceed history_bytes and request_bytes")
    required_seconds = settings["timeouts"]["network_wait_seconds"] + settings["workflow"]["total_seconds"]
    if settings["timeouts"]["mcp_upstream_seconds"] < required_seconds:
        raise ValueError("MCP upstream timeout must cover workflow and network wait")
    if settings["timeouts"]["turn_seconds"] > settings["timeouts"]["max_turn_seconds"]:
        raise ValueError("runtime config timeouts.turn_seconds must not exceed role timeout cap")
    if settings['timeouts']['min_turn_seconds'] >= settings['timeouts']['turn_seconds']:
        raise ValueError('runtime config timeouts.min_turn_seconds must be below turn_seconds')
    if settings['timeouts']['turn_response_margin_seconds'] < (2 * MEMORY['timeouts']['memory_session_start_seconds']
                                                        + MEMORY['timeouts']['memory_session_finish_seconds']):
        raise ValueError('runtime config timeouts.turn_response_margin_seconds must cover memory session requests')
    return settings


MEMORY = load_memory_config()
RUNTIME = load_runtime_config()
