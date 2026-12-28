"""Wire fields consumed by AX workers. Keep extra producer fields intact."""
from typing import Literal

from typing_extensions import Required, TypedDict


class AgentOutcome(TypedDict, total=False):
    implementation_possible: bool
    answer: str
    status: Literal['completed', 'blocked', 'failed', 'partial']
    reason: str
    revision: str | None
    verification_status: str
    errors: list[str]
    remaining_work: list[str]
    evidence: list[str]
    artifacts: list[dict]


class VerificationEvidence(TypedDict, total=False):
    revision: str | None
    observedAt: str
    kind: str
    status: str
    sourceSessionId: str
    workingTreeClean: bool
    summary: str


class DelegationResult(TypedDict, total=False):
    sessionId: str
    work_key: str
    role: str
    stage: str
    reportedAt: str
    outcome: AgentOutcome
    observations: list[VerificationEvidence]


class WorkflowCheckpoint(TypedDict, total=False):
    implementation_possible: bool
    messages: list[dict]
    harness2_trial: dict
    harness2_feedback: dict
    run_id: str
    outcome: AgentOutcome | None
    child_recoveries: dict
    handoff_recoveries: list[str]
    tool_evidence: list[VerificationEvidence]
    included_intervention_ids: list[str]
    intervention_ids: list[str]
    user_updates: dict
    memory_scope_changed: bool
    network_pause: dict
    pr_tree: str
    completed_delegations: dict
    pr_repair: bool
    pr_observations: list[str]
    published_pr: dict
    auto_pr_checkout: bool
    sonar_report: dict
    eval_summary: list[str]
    operator_progress: dict
    pending_git_checks: list[str]
    last_passed_suite: str
    await_tasks: dict
    review_progress: dict


class MemoryRecord(TypedDict, total=False):
    session_id: Required[str]
    dataset_name: Required[str]
    role: Required[str]
    status: Required[Literal['running', 'completed', 'failed']]
    outcome: str
    reason: str
    errors: list[str]
    tools: list[dict]
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    cost_reported: bool
    resumed: bool
    first_action_ms: int | None
    reused_checks: int
    corrections: int
    correction_attempts: int
    memories_saved: int


class PublicationReceipt(TypedDict):
    state: str


class PRReadiness(TypedDict, total=False):
    ready: Required[bool]
    revision: str
    current: bool
    repository: str
    pull_request: int
    criteria: dict[str, dict]
    gaps: dict[str, dict]


class ToolResult(TypedDict, total=False):
    exit_code: Required[int | None]
    revision: str | None
    revision_after: str | None
    dirty: int | None
    dirty_after: int | None
    timed_out: bool
    reused: bool
    cache_key: str
    summary: str | None
