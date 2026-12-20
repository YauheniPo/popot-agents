import json

from popot_agents.work_evidence import observe_tool_result

SHA = '882eea209bebdcea15141b875b12819072d4ca8d'


def bash(output, command, exit_code=0):
    return observe_tool_result('bash', {'command': command}, f'exit_code={exit_code}\n{output}', 'call-1')


def test_git_commit_is_observed_as_publication_pending_not_published():
    receipt = bash('[feat/async 882eea2] Add regression tests\n', 'git commit -m "Add regression tests"')
    assert receipt['kind'] == 'commit'
    assert receipt['status'] == 'observed'
    assert 'publication is separate' in receipt['summary']


def test_git_push_is_observed_as_publication():
    for output in (' \t882eea2..15d3e77 HEAD -> feat/async\n',
                   ' * [new branch] HEAD -> feat/async\n',
                   ' + 882eea2...15d3e77 HEAD -> feat/async (forced update)\n',
                   ' - [deleted]         feat/async\n',
                   '*\tHEAD:refs/heads/feat/async\t[new branch]\n'):
        receipt = bash(output, 'git push origin HEAD:feat/async')
        assert receipt['kind'] == 'publication'
        assert receipt['status'] == 'observed'


def test_push_during_checks_keeps_both_effects_and_dry_run_is_not_a_publication():
    output = '1 passed\n   882eea2..15d3e77 HEAD -> topic\n'
    receipt = bash(output, 'python -m pytest -q && git push origin HEAD:topic')
    assert receipt['kind'] == 'checks'
    assert receipt['updatedRemoteRef'] is True
    assert bash(output, 'git push --dry-run origin HEAD:topic') is None


def test_push_survives_the_receipt_window_until_another_push():
    from popot_agents.work_evidence import MAX_RECEIPTS, retain_evidence
    push = bash('   882eea2..15d3e77 HEAD -> topic', 'git push origin HEAD:topic')
    receipts = [push]
    for i in range(MAX_RECEIPTS + 3):
        receipts = retain_evidence(receipts, {**push, 'callId': str(i), 'kind': 'checks'})
    assert len(receipts) == MAX_RECEIPTS
    assert push in receipts


def test_revision_read_back_is_recorded_for_git_rev_parse():
    receipt = bash(f'{SHA}\n', 'git rev-parse HEAD')
    assert receipt['kind'] == 'revision'
    assert receipt['revision'] == SHA


def test_github_commit_read_uses_the_tool_payload_revision():
    receipt = observe_tool_result('github_get_commit', {}, json.dumps({'sha': SHA}), 'call-2')
    assert receipt['kind'] == 'revision'
    assert receipt['revision'] == SHA


def test_ci_failures_are_named_in_the_receipt():
    payload = {'check_runs': [{'name': 'CodeQL', 'conclusion': 'failure'},
                              {'name': 'tests', 'conclusion': 'success'}]}
    receipt = bash(json.dumps(payload), 'gh pr checks 37')
    assert receipt['kind'] == 'ci'
    assert receipt['status'] == 'failed'
    assert receipt['summary'] == 'CI failures: CodeQL'


def test_ci_pending_checks_are_reported_as_pending_names():
    payload = {'check_runs': [{'name': 'SonarQube Cloud Quality Gate', 'conclusion': None}]}
    receipt = bash(json.dumps(payload), 'gh pr checks 37')
    assert receipt['kind'] == 'ci'
    assert receipt['status'] == 'observed'
    assert 'CI pending: SonarQube Cloud Quality Gate' in receipt['summary']


def test_passing_ci_checks_are_recorded_as_passed():
    payload = {'check_runs': [{'name': 'tests', 'conclusion': 'success'},
                              {'name': 'docs', 'conclusion': 'skipped'}]}
    receipt = bash(json.dumps(payload), 'gh pr checks 37')
    assert receipt['kind'] == 'ci'
    assert receipt['status'] == 'passed'


def test_noop_push_does_not_claim_remote_publication():
    assert bash('Everything up-to-date', 'git push origin HEAD:topic') is None


def test_clean_checkout_uses_run_checks_revision_bound_to_latest_workspace_call():
    from popot_agents.work_evidence import last_clean_checkout

    messages = [
        {'role': 'assistant', 'tool_calls': [{'id': 'check', 'function': {'name': 'run_checks'}}]},
        {'role': 'tool', 'tool_call_id': 'check', 'content': 'verified'},
    ]
    receipt = {'callId': 'check', 'tool': 'run_checks', 'source': 'tool_result',
               'revision': SHA, 'workingTreeClean': True}
    assert last_clean_checkout(messages, [receipt]) == SHA


def test_pr_readback_reports_empty_and_paginated_results():
    arguments = {'owner': 'example', 'repo': 'project', 'pullNumber': 42, 'method': 'get_check_runs'}
    for body, summary in (
        ({'total_count': 0, 'check_runs': []}, 'No check runs returned for this PR head.'),
        ({'total_count': 2, 'check_runs': [{'head_sha': SHA, 'name': 'CI', 'conclusion': 'success'}]},
         'Additional check runs were not returned on this page.'),
    ):
        result = observe_tool_result('mcp__github__pull_request_read', arguments, json.dumps(body), 'list')
        assert result['status'] == 'observed'
        assert result['summary'] == summary
        assert result['revisionSource'] == 'pr_checks'
    unpinned = observe_tool_result('mcp__github__pull_request_read',
        {'method': 'get_check_runs'}, '{"check_runs":[]}', 'missing-scope')
    assert 'revisionSource' not in unpinned
    mixed = observe_tool_result('mcp__github__pull_request_read', arguments, json.dumps({'check_runs': [
        {'head_sha': SHA, 'conclusion': 'success'}, {'head_sha': 'f' * 40, 'conclusion': 'success'}]}), 'mixed')
    assert 'revisionSource' not in mixed


def test_workflow_run_listing_keeps_counts_and_conclusions_without_certifying_pr_checks():
    arguments = {'owner': 'example', 'repo': 'project', 'method': 'list_workflow_runs'}
    runs = [{'name': 'CI', 'conclusion': 'failure', 'head_sha': SHA},
            {'name': 'Security', 'conclusion': 'success', 'head_sha': 'f' * 40}]
    body = {'method': 'list_workflow_runs', 'workflow_runs': {'total_count': 1247, 'workflow_runs': runs}}
    mixed = observe_tool_result('mcp__github__actions_list', arguments, json.dumps(body), 'list')
    assert mixed['status'] == 'observed'
    assert mixed['summary'] == 'Listed 2 of 1247 workflow runs. CI failures: CI'
    assert 'revision' not in mixed
    body['workflow_runs'] = {'total_count': 1, 'workflow_runs': [runs[-1]]}
    single = observe_tool_result('mcp__github__actions_list', arguments, json.dumps(body), 'single')
    assert single['status'] == 'observed'
    assert single['revision'] == 'f' * 40
    assert 'revisionSource' not in single
    body['workflow_runs'] = {'total_count': 0, 'workflow_runs': []}
    empty = observe_tool_result('mcp__github__actions_list', arguments, json.dumps(body), 'empty')
    assert empty['status'] == 'observed'
    assert empty['summary'] == 'Listed 0 workflow runs.'
    assert 'revision' not in empty


def test_git_checkout_rejects_mixed_stdout_as_a_clean_tree_receipt():
    result = bash(f'{SHA}\n0\nextra diagnostic', 'git rev-parse HEAD && git status --porcelain | wc -l')
    assert result['revision'] == SHA
    assert 'workingTreeClean' not in result


def test_evidence_without_publication_keeps_latest_receipts_at_capacity():
    from popot_agents.work_evidence import MAX_RECEIPTS, retain_evidence

    scope = {'runId': 'one', 'kind': 'ci', 'observedAt': '2026-12-01T10:00:00Z'}
    old = [{**scope, 'callId': str(i)} for i in range(MAX_RECEIPTS)]
    new = {**scope, 'callId': 'latest'}
    assert retain_evidence(old, new) == old[1:] + [new]


def test_neutral_secret_finding_cannot_certify_pr_and_skipped_docs_can():
    payload = {'check_runs': [{'name': 'docs', 'conclusion': 'skipped'},
        {'name': 'GitGuardian Security Checks', 'conclusion': 'neutral',
         'app': {'slug': 'gitguardian'}, 'output': {'title': '1 secret uncovered!'}}]}
    assert bash(json.dumps(payload), 'gh pr checks 74')['status'] == 'failed'
    payload['check_runs'][1]['output'] = {}
    assert bash(json.dumps(payload), 'gh pr checks 74')['status'] == 'observed'
    payload['check_runs'][1].update(conclusion='success', output={'title': 'No secrets detected'})
    assert bash(json.dumps(payload), 'gh pr checks 74')['status'] == 'passed'


def test_repeated_reads_keep_latest_checks_and_assessment_only_for_the_current_run():
    from popot_agents.work_evidence import MAX_RECEIPTS, retain_evidence

    scope = {'runId': 'one', 'observedAt': '2025-01-01T10:00:00Z'}
    old = {**scope, 'kind': 'checks', 'callId': 'old'}
    suite = {**scope, 'kind': 'checks', 'callId': 'suite'}
    assessment = {**scope, 'kind': 'pr_readiness', 'callId': 'assessment'}
    receipts = [old, suite, assessment]
    for run in ('one', 'two'):
        for index in range(MAX_RECEIPTS + 1):
            receipts = retain_evidence(receipts, {**scope, 'runId': run, 'kind': 'revision',
                                                 'callId': f'{run}-{index}'})
        assert len(receipts) == MAX_RECEIPTS
        assert old not in receipts
        if run == 'one':
            assert receipts[:2] == [suite, assessment]
        else:
            assert all(item['runId'] == run for item in receipts)


def test_invalid_check_arguments_do_not_count_as_running_another_suite():
    from popot_agents.work_evidence import observe_tool_result, pr_progress_keys

    rejected = observe_tool_result('run_checks', {}, '{"isError":true,"error":"invalid arguments"}', 'bad')
    assert rejected['status'] == 'failed'
    assert not pr_progress_keys([rejected])


def test_saved_json_is_not_a_live_head():
    payload = {'number': 118, 'head': {'sha': SHA}, 'base': {'repo': {'full_name': 'team/repo'}}}
    assert bash(json.dumps(payload), 'cat previous-pr.json') is None


def test_checkout_or_amend_cannot_relabel_tests():
    from popot_agents.work_evidence import reusable_checks
    for change in ('git checkout feature', 'git commit --amend --no-edit'):
        receipt = bash(f'2 passed\n{SHA}\n', f'pytest -q; {change}; git rev-parse HEAD')
        assert not reusable_checks([receipt], SHA)


def test_require_before_and_after_checkout_for_check_reuse():
    from popot_agents.work_evidence import reusable_checks
    receipt = bash(f'2 passed\n{SHA}\nDIRTY=0\n', 'pytest -q; git rev-parse HEAD; echo DIRTY=0')
    assert receipt['status'] == 'passed'
    assert not reusable_checks([receipt], SHA)
