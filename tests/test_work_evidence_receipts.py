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


def test_neutral_secret_finding_cannot_certify_pr_and_skipped_docs_can():
    payload = {'check_runs': [{'name': 'docs', 'conclusion': 'skipped'},
        {'name': 'GitGuardian Security Checks', 'conclusion': 'neutral',
         'app': {'slug': 'gitguardian'}, 'output': {'title': '1 secret uncovered!'}}]}
    assert bash(json.dumps(payload), 'gh pr checks 74')['status'] == 'failed'
    payload['check_runs'][1]['output'] = {}
    assert bash(json.dumps(payload), 'gh pr checks 74')['status'] == 'observed'
    payload['check_runs'][1].update(conclusion='success', output={'title': 'No secrets detected'})
    assert bash(json.dumps(payload), 'gh pr checks 74')['status'] == 'passed'
