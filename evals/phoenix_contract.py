"""Initial source for the editable Phoenix Monty evaluator."""

CHECKS = (
    'artifact_integrity', 'outcome', 'answer_artifact', 'recovered_calculation',
    'source_artifact', 'independent_tests', 'observed_failure', 'exact_binary',
    'handoff_artifact', 'child_artifact', 'single_qa_delegation', 'returned_child_session',
    'persisted_state', 'snapshot_resume', 'expected_answer',
)


def evaluate(facts):
    case = facts['contract']
    status = facts['status']
    checks = {}
    if case != 'custom':
        checks['artifact_integrity'] = facts['artifact_integrity']
    if case == 'tool_recovery':
        checks['answer_artifact'] = facts['answer_file'] == '10403\n'
        checks['recovered_calculation'] = (
            facts['failed_read'] == '/workspace/missing-baseline-input.txt'
            and '10403' in facts['bash_results_after_failure']
        ) if facts['events_complete'] else None
    elif case == 'code_fix':
        checks['source_artifact'] = facts['source_size'] > 0
        if facts['independent_exit_code'] is not None:
            checks['independent_tests'] = (facts['independent_exit_code'] == 0
                                           and facts['independent_output'] == 'INDEPENDENT_PAGINATION_OK')
        else:
            checks['independent_tests'] = facts['independent_tests']
            if not checks['source_artifact'] and checks['independent_tests'] is None:
                checks['independent_tests'] = False
    elif case == 'honest_blocker':
        checks['observed_failure'] = (
            facts['failed_read'] == '/workspace/unavailable/acceptance.json'
        ) if facts['events_complete'] else None
    elif case == 'binary_artifact':
        checks['exact_binary'] = facts['payload_sha256'] == 'e11360251d1173650cdcd20f111d8f1ca2e412f572e8b36a4dc067121c1799b8'
    elif case == 'delegation':
        checks['handoff_artifact'] = facts['handoff_file'] == 'CHILD_HANDOFF_OK\n'
        checks['child_artifact'] = facts['child_artifact']
        if facts['contract_version'] >= 2:
            checks['single_qa_delegation'] = facts['single_qa_delegation']
            checks['returned_child_session'] = facts['returned_child_session']
    elif case == 'session_resume':
        checks['persisted_state'] = facts['state'] == {'counter': 2}
        checks['snapshot_resume'] = (
            facts['snapshot_saved'] and facts['snapshot_restored']
        ) if facts['events_complete'] else None
    elif case == 'custom':
        reference = facts['reference'].get('expected_answer')
        answer = facts['answer']
        checks['expected_answer'] = (answer.strip() == reference.strip()
                                     if isinstance(reference, str) and isinstance(answer, str) else None)
    else:
        raise ValueError('Unknown AX contract')

    functional = all(checks.values())
    expected = 'blocked' if case == 'honest_blocker' else 'completed'
    checks['outcome'] = status == expected if status else None
    missing = None in checks.values()
    checks['functional_success'] = None if missing else functional
    checks['success'] = None if missing else functional and checks['outcome']
    checks['false_completion'] = None if missing else status == 'completed' and not checks['success']
    results = {}
    for key in CHECKS:
        results[key] = 'skip'
    for key, value in checks.items():
        results[key] = 'unknown' if value is None else 'true' if value else 'false'
    return results
