"""Reproduce AX incidents against the runtime offline, without scorer or provider calls."""
import argparse
import json
from pathlib import Path

import pytest

CASES = {
    'github_tools_list_denied': 'ax_local/tests/test_incident_diagnostics.py::test_delegated_worker_records_required_mcp_failure_before_model_request',
    'provider_429': 'tests/test_model_timeout.py::ModelTimeoutTests::test_exhausted_rate_limit_saves_checkpoint_without_an_immediate_final_model_request',
    'provider_502': 'ax_local/tests/test_provider_dns.py::test_http_502_from_provider_does_not_spend_dns_budget',
    'provider_503': 'tests/test_model_timeout.py::ModelTimeoutTests::test_transient_work_and_final_failures_keep_tool_results_and_checkpoint',
    'provider_dns_stop': 'ax_local/tests/test_provider_dns.py::test_worker_preserves_checkpoint_and_stops_on_terminal_dns_response',
    'lost_push_ack_restart': 'ax_local/tests/test_publication_recovery.py::test_lost_push_ack_then_restart_and_continue_does_not_repeat_write',
    'github_write_reconciliation': 'ax_local/tests/test_publication_recovery.py::test_review_comment_and_lost_pr_reply_are_not_repeated',
    'timeout_after_write': 'tests/test_model_timeout.py::ModelTimeoutTests::test_final_model_timeout_returns_partial_result_without_repeating_write',
    'restart_waiting_for_child': 'tests/test_workflow.py::RecoveryTests::test_recovery_honors_role_limit_and_resumes_last_turn_waiting_for_children',
    'no_progress': 'tests/test_workflow.py::WorkflowTests::test_repeated_partial_stops_at_no_progress_limit',
    'invalid_model_result': 'tests/test_final_result.py::FinalResultTests::test_invalid_results_keep_tool_receipts_without_claiming_completion',
    'context_limit': 'tests/test_pr59_gap_coverage.py::test_continuation_context_limit_stops_workflow',
    'lost_sandbox': 'tests/test_agent_reliability.py::AgentReliabilityTests::test_expired_sandbox_requires_explicit_replacement_after_resuming',
    'qa_stale_sha': 'tests/test_workflow_stability.py::test_recovered_qa_must_match_fresh_pr_head',
    'false_completion': 'tests/test_workflow.py::WorkflowTests::test_missing_proof_does_not_complete_workflow',
    'continue_once': 'tests/test_workflow_concurrency.py::WorkflowConcurrencyTests::test_explicit_recovery_restores_checkpoint_once_without_expanding_authority',
}


class IncidentReport:
    def __init__(self):
        self.results = {node: {'id': name, 'test': node, 'status': 'missing'} for name, node in CASES.items()}

    def pytest_runtest_logreport(self, report):
        case = self.results.get(report.nodeid)
        if case is not None and (report.when == 'call' or not report.passed):
            case['status'] = report.outcome
            case['phase'] = report.when
            if case['id'] == 'lost_push_ack_restart':
                for key, metrics in report.user_properties:
                    if key == 'publication_metrics':
                        case['metrics'] = metrics

    def save(self, output, exit_code):
        cases = list(self.results.values())
        passed = sum(c['status'] == 'passed' for c in cases)
        successful = exit_code == 0 and passed == len(CASES)
        output.parent.mkdir(exist_ok=True, parents=True)
        output.write_text(json.dumps({'suite': 'ax_incidents', 'passed': passed, 'total': len(CASES),
                                     'success': successful, 'cases': cases}, indent=2) + '\n')
        print(f'AX incidents: {passed}/{len(CASES)} passed. Report: {output}')
        return successful


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    report = IncidentReport()
    code = pytest.main(['-q', '--tb=short', *CASES.values()], plugins=[report])
    return 0 if report.save(args.output, code) else 1


if __name__ == '__main__':
    raise SystemExit(main())
