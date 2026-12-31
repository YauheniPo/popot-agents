"""Prompt configuration preserves text and treats substitutions as plain data."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class PromptConfigTests(unittest.TestCase):
    def test_pr_guidance_follows_the_contract_and_delegation_capabilities(self):
        from unittest.mock import Mock
        from tests.test_agent_reliability import AgentReliabilityTests
        helper = AgentReliabilityTests()
        target = {'repository': 'team/repo', 'pullRequest': 7, 'coverage_scope': 'patch',
                  'minimum_coverage': 99, 'issues': True, 'repair': True}
        for requirements in (None, target):
            for coordinator in (True, False):
                with self.subTest(requirements=requirements, coordinator=coordinator):
                    _, _, bodies = helper.run_sequence([helper.result('partial', remaining=['Check evidence'])],
                        role={'_ax_role': 'planner' if coordinator else 'backend_engineer',
                              '_workflow_coordinator': coordinator, 'tools': [] if coordinator else ['pr_readiness']},
                        delegate=Mock() if coordinator else None,
                        run_context={'run_id': 'r', 'authorization': ['Analyze the task'], 'pr_requirements': requirements})
                    messages = json.dumps(bodies[0]['messages'])
                    self.assertEqual('include_gaps=true' in messages, bool(requirements))
                    self.assertEqual('monitors pending CI' in messages, bool(requirements and coordinator))

    def test_branch_publication_keeps_ci_duty_without_pr_coverage_instructions(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        helper = AgentReliabilityTests()
        _, _, bodies = helper.run_sequence([helper.result()], role={'tools': []},
            run_context={'run_id': 'r', 'session_id': 'owner', 'publication_owner': 'owner',
                         'publication_journal': True, 'authorization': ['Publish the change']})
        messages = json.dumps(bodies[0]['messages'])
        self.assertIn('pushed SHA', messages)
        self.assertNotIn('include_gaps=true', messages)

    def test_coordinator_routes_explicit_thread_resolution_and_verifies_pr_coverage(self):
        from popot_agents.prompts import render_prompt
        coordinator = render_prompt('workflow/coordinator')
        contract = render_prompt('workflow/task_contract')
        for fact in ('security checks', 'can_clarify', 'clarification_required', 'questions'):
            self.assertIn(fact, contract)
        scope = render_prompt('workflow/scope', scope='{}')
        pr_scope = render_prompt('workflow/pr_scope')
        coordinator += render_prompt('workflow/pr_coordinator')
        self.assertIn('CI start delayed', pr_scope)
        self.assertIn('instead of repeating the watch', pr_scope)
        for option in ('wait_for_ci=true', 'background=true', 'include_gaps=true', 'read_file files='):
            self.assertNotIn(option, scope)
            self.assertIn(option, pr_scope)
        for fact in ('stage=consultation', 'wait_for="none"', 'monitors pending CI', 'resolve_thread',
                     'code_reviewer', 'read_child_artifact', 'Security Hotspots',
                     'new vulnerabilities', 'Quality Gate', 'Sonar new_coverage', 'Codecov patch coverage'):
            self.assertIn(fact, coordinator)
        review = render_prompt('review/source_and_publication')
        for fact in ('resolve_thread', 'threadId', 'get_review_comments', 'get_check_runs'):
            self.assertIn(fact, review)
        inspection = render_prompt('tools/inspection')
        for fact in ('get_component_measures', 'pullRequest', 'new_coverage', 'new_lines_to_cover',
                     'new_conditions_to_cover', 'not applicable', '/api/measures/component', 'periods'):
            self.assertIn(fact, inspection)

    def test_pr_workflow_verifies_ancestry_and_checkpoints_before_long_checks(self):
        from popot_agents.prompts import render_prompt
        inspection = render_prompt('tools/inspection')
        for fact in ('mergeable_state', 'behind_by', 'merge-base --is-ancestor',
                     '--is-shallow-repository', '/compare/{base_sha}...{head_sha}', 'mergeable=true'):
            self.assertIn(fact, inspection)
        budget = render_prompt('workflow/budget', budget='{}')
        self.assertIn('before long checks', budget)
        self.assertIn('git rev-parse HEAD', budget)
        coordinator = render_prompt('workflow/coordinator')
        self.assertIn('delegate_task.repository_path', coordinator)
        self.assertIn('request the bundle from the implementation owner', coordinator)

    def test_initial_budget_boundary_assesses_partial_work_before_corrections(self):
        from popot_agents.prompts import render_prompt
        budget = render_prompt('workflow/budget', budget='{}')
        coordinator = render_prompt('workflow/coordinator')
        review = render_prompt('review/verification')
        for prompt in (budget, coordinator):
            self.assertIn('partial checkpoint', prompt)
            self.assertIn('green tests or publication', prompt)
        self.assertIn('delegation', budget)
        self.assertIn('does not certify uncommitted changes', review)
        self.assertIn('read_child_artifact', coordinator)

    def test_inspection_distinguishes_github_identifiers_and_fetches_missing_git_refs(self):
        from popot_agents.prompts import render_prompt
        prompt = render_prompt('tools/inspection')
        for text in ('check-run ID', 'workflow run_id', 'job_id', 'failed_only=true',
                     'git_clone(commit_sha=', 'git fetch origin'):
            self.assertIn(text, prompt)

    def test_inspection_uses_verified_sonar_project_key_instead_of_repository_name(self):
        from popot_agents.prompts import render_prompt

        prompt = render_prompt('tools/inspection')
        for text in ('sonar-project.properties', 'sonar.projectKey', 'Use the exact key',
                     'verify the project key and scope before retrying'):
            self.assertIn(text, prompt)

    def test_code_scanning_fallback_checks_the_pr_analysis_and_open_alerts(self):
        from popot_agents.prompts import render_prompt
        inspection = render_prompt('tools/inspection')
        for text in ('code-scanning/analyses?ref=', 'code-scanning/alerts?ref=',
                     'state=open', 'commits/{analysis_sha}', 'results_count', 'language/category',
                     'os.environ["GITHUB_PERSONAL_ACCESS_TOKEN"]', 'empty alert list alone'):
            self.assertIn(text, inspection)

    def test_final_report_cannot_announce_a_continuation_without_a_tool_result(self):
        from popot_agents.prompts import render_prompt
        prompt = render_prompt('reporting/final', result_contract='')
        self.assertIn('This turn has ended', prompt)
        self.assertIn('Do not announce that you are resuming', prompt)

    def test_review_checks_the_draft_revision_and_published_body(self):
        from popot_agents.prompts import render_prompt
        prompt = render_prompt('review/source_and_publication')
        for detail in ('get_reviews', 'commit_id', 'review ID', 'published body', 'CodeQL'):
            self.assertIn(detail, prompt)

    def test_coordinator_routes_repository_execution_to_capable_specialists(self):
        from popot_agents.prompts import render_prompt
        prompt = render_prompt('workflow/coordinator')
        self.assertIn('repository execution directly to backend_engineer', prompt)
        self.assertIn('Configured capabilities', prompt)
        self.assertNotIn('they cannot list directories', prompt)
        self.assertIn('current worker', prompt)

    def test_runtime_exposes_selected_credential_presence_without_values(self):
        import io
        import os
        from popot_agents.worker.pi_session import run_session
        calls = []
        def respond(req, **kwargs):
            calls.append(json.loads(req.data))
            return io.BytesIO(json.dumps({'choices':[{'message':{'content':'done'}}]}).encode())
        with patch.dict(os.environ, {'HARNESS_BASE_URL':'http://test/v1','HARNESS_MODEL':'test',
                'HARNESS_TOOL_ENV_NAMES_JSON':'["GITHUB_PERSONAL_ACCESS_TOKEN","SONAR_TOKEN"]',
                'GITHUB_PERSONAL_ACCESS_TOKEN':'private-credential-value'},clear=True), \
             patch('popot_agents.worker.model_transport.request.urlopen',side_effect=respond):
            run_session('inspect',{'tools':['bash'],'env_names':['GITHUB_PERSONAL_ACCESS_TOKEN','SONAR_TOKEN']})
        instructions = '\n'.join(m.get('content','') for m in calls[0]['messages'] if m['role']=='system')
        self.assertIn('Runtime credential availability',instructions)
        self.assertIn('"GITHUB_PERSONAL_ACCESS_TOKEN": true',instructions)
        self.assertIn('"SONAR_TOKEN": false',instructions)
        self.assertNotIn('private-credential-value',instructions)

    def test_coordinator_reuses_qa_and_uses_actual_credential_inventory(self):
        from popot_agents.prompts import render_prompt
        prompt = render_prompt('workflow/coordinator')
        for text in ('mcp_catalog_mismatch','GITHUB_PERSONAL_ACCESS_TOKEN',
                     'security_engineer','read-only diagnostic assignment'):
            self.assertIn(text,prompt)
        inspection = render_prompt('tools/inspection')
        self.assertIn('Runtime credential availability',inspection)
        self.assertIn('GITHUB_PERSONAL_ACCESS_TOKEN',inspection)

    def test_local_handoff_preserves_commit_identity_and_recovered_errors_are_evidence(self):
        from popot_agents.prompts import render_prompt
        handoff = render_prompt('delegation/handoff', handoff='source', context='task')
        self.assertIn('repository_path', handoff)
        self.assertIn('git bundle', handoff)
        contract = render_prompt('reporting/result_contract', artifact_count_limit=16,
                                 artifact_byte_limit=24000, artifact_total_byte_limit=1000000)
        self.assertIn('Recovered tool failures belong in evidence', contract)

    def test_operator_reports_require_primary_sources_and_metric_scope(self):
        from popot_agents.prompts import render_prompt
        role = json.loads((Path(__file__).resolve().parents[1] / 'config/roles/project_operator.json').read_text())
        for prompt in (role['instructions'], render_prompt('holmes/diagnosis')):
            for text in ('25m', 'exit code', 'requests/limits', 'utilization', 'timestamp'):
                self.assertIn(text, prompt)
        for text in ('no_data', 'source_type=analysis', 'warm_workers', 'connection count'):
            self.assertIn(text, role['instructions'])
        extraction = render_prompt('memory/extract', max_memories=5)
        self.assertIn('evidence_sources', extraction)
        self.assertIn('analysis', extraction)
        self.assertIn('no_data', extraction)

    def test_cached_child_reconciliation_requires_an_explicit_assignment_link(self):
        from popot_agents.prompts import render_prompt
        instructions = render_prompt('delegation/instructions', role='planner', review_routing='')
        self.assertIn('completed replacement', instructions)
        self.assertIn('replaces_session_id', instructions)
        self.assertIn('exact original task', instructions)
        self.assertIn('Never start a replacement for a resumable child', instructions)

    def test_corrections_are_not_forbidden_by_the_expired_initial_window(self):
        from popot_agents.prompts import render_prompt
        budget = render_prompt('workflow/budget', budget='{}')
        for text in ('implementation_limited=false', 'zero', 'required corrections',
                     'workflow_seconds_remaining', 'hard deadline'):
            self.assertIn(text, budget)
        self.assertIn('latest budget', budget)
        self.assertIn('not optional implementation', budget)

    def test_numeric_acceptance_targets_need_an_authoritative_source(self):
        from popot_agents.prompts import render_prompt
        contract = render_prompt('reporting/result_contract', artifact_count_limit=16,
                                 artifact_byte_limit=24000, artifact_total_byte_limit=1000000)
        self.assertIn('Do not invent numeric acceptance targets', contract)
        self.assertIn('explicit repository requirement', contract)
        self.assertIn('assumption is not a blocking acceptance criterion', contract)

    def test_sonar_pr_binding_uses_pr_specific_revision_instead_of_main_analyses(self):
        from popot_agents.prompts import render_prompt
        inspection = render_prompt('tools/inspection')
        for text in ('project_pull_requests/list', 'commit.sha', 'analysisDate',
                     'project_analyses', 'does not prove'):
            self.assertIn(text, inspection)

    def test_sonar_pr_repair_starts_from_bounded_findings(self):
        from popot_agents.prompts import render_prompt
        inspection = render_prompt('tools/inspection')
        for text in ('/api/issues/search', 'pullRequest=<number>', 'small pages',
                     'checkpoint a focused correction before waiting'):
            self.assertIn(text, inspection)

    def test_exported_reports_cannot_claim_a_newer_revision_than_the_assessment(self):
        from popot_agents.prompts import render_prompt
        contract = render_prompt('reporting/result_contract', artifact_count_limit=16,
                                 artifact_byte_limit=24000, artifact_total_byte_limit=1000000)
        for text in ('report artifacts', 'structured revision', 'superseded', 'PR metadata'):
            self.assertIn(text, contract)

    def test_missing_prerequisites_require_revision_bound_ci_and_test_guard_evidence(self):
        from popot_agents.prompts import render_prompt
        inspection = render_prompt('tools/inspection')
        coordinator = render_prompt('workflow/coordinator')
        for text in ('exact revision', 'CI services', 'test guards', 'opt-in',
                     'already configured', 'new external service'):
            self.assertIn(text, inspection)
        for text in ('missing prerequisite', 'observed failure', 'configured CI',
                     'routine', 'uncovered lines', 'number of tests'):
            self.assertIn(text, coordinator)

    def test_review_assignment_does_not_follow_a_moving_pr_head_implicitly(self):
        from popot_agents.prompts import render_prompt
        review = render_prompt('review/verification')
        coordinator = render_prompt('workflow/coordinator')
        for text in ('assigned revision', 'PR head moves', 'completed', 'current head'):
            self.assertIn(text, review)
        for text in ('revision=', 'new revision', 'verification_status=failed',
                     'completed assessment', 'implementation owner'):
            self.assertIn(text, coordinator)

    def test_qa_prepares_project_dependencies_and_preserves_node_skip_evidence(self):
        from popot_agents.prompts import render_prompt
        qa = render_prompt('delegation/qa')
        for value in ('python -m venv', 'requirements', 'same interpreter', '--test-reporter=tap',
                      'WORKSPACE_UPSTREAM_DIR', 'skip', 'tail'):
            self.assertIn(value, qa)

    def test_repository_readback_and_summary_only_verification_are_distinguished(self):
        from popot_agents.prompts import render_prompt
        contract = render_prompt('reporting/result_contract', artifact_count_limit=16,
                                 artifact_byte_limit=24000, artifact_total_byte_limit=1000000)
        coordinator = render_prompt('workflow/coordinator')
        for text in ('get_file_contents', 'repo://', 'blob SHA', 'Python'):
            self.assertIn(text, contract)
        for text in ('summary-only', 'analysis-only', 'already observed'):
            self.assertIn(text, coordinator)

    def test_result_contract_requires_scoped_findings_and_same_call_check_provenance(self):
        from popot_agents.prompts import render_prompt
        contract = render_prompt('reporting/result_contract', artifact_count_limit=16,
                                 artifact_byte_limit=24000, artifact_total_byte_limit=1000000)
        for text in ('"findings":[]', 'in_scope', 'out_of_scope', 'rationale',
                     'Minor', 'HEAD=', 'DIRTY=', 'test exit code'):
            self.assertIn(text, contract)

    def test_substitution_is_strict_and_not_recursive(self):
        from popot_agents import prompts
        with tempfile.TemporaryDirectory() as directory, patch.object(prompts, 'PROMPTS_ROOT', Path(directory)):
            Path(directory, 'example.md').write_text('Role: {{role}}\nJSON: {"ok":true}\n', encoding='utf-8')
            self.assertIn('{{other}}', prompts.render_prompt('example', role='{{other}}'))
            self.assertIn('{"ok":true}', prompts.render_prompt('example', role='QA'))
            with self.assertRaisesRegex(ValueError, 'role'):
                prompts.render_prompt('example')
            with self.assertRaisesRegex(ValueError, 'extra'):
                prompts.render_prompt('example', role='QA', extra='unused')

    def test_missing_empty_and_external_templates_fail_explicitly(self):
        from popot_agents import prompts
        with tempfile.TemporaryDirectory() as directory, patch.object(prompts, 'PROMPTS_ROOT', Path(directory)):
            Path(directory, 'empty.md').write_text(' \n')
            for name in ('missing', 'empty', '../outside', '/tmp/outside'):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    prompts.render_prompt(name)

    def test_child_check_prompt_keeps_local_and_remote_verification_separate(self):
        from popot_agents.prompts import render_prompt
        prompt = render_prompt('workflow/child_checks', checks='[{"kind":"checks"},{"kind":"ci"}]')
        self.assertIn('Report local test results separately from GitHub Actions.', prompt)
        self.assertIn('A green quality gate does not prove a separate coverage threshold', prompt)
        self.assertIn('[{"kind":"checks"},{"kind":"ci"}]', prompt)

    def test_migrated_text_matches_pre_migration_baseline(self):
        from popot_agents.prompts import render_prompt
        fixture = json.loads((Path(__file__).parent / 'fixtures/prompt_baseline.json').read_text())
        for name, expected in fixture.items():
            with self.subTest(name=name):
                rendered = render_prompt(name, **expected.get('values', {}))
                digest = hashlib.sha256(' '.join(rendered.split()).encode()).hexdigest()
                self.assertEqual(digest, expected['sha256'])

    def test_delegation_policy_uses_configuration(self):
        from popot_agents import prompts
        from popot_agents.worker.delegation_policy import delegation_instructions
        with tempfile.TemporaryDirectory() as directory, patch.object(prompts, 'PROMPTS_ROOT', Path(directory)):
            folder = Path(directory, 'delegation')
            folder.mkdir()
            (folder / 'instructions.md').write_text('Configured {{role}}; {{review_routing}}')
            tools = {'delegate_task': {'schema': {'function': {'description': 'QA capability',
                'parameters': {'properties': {'role': {'enum': ['qa_engineer']}}}}}}}
            self.assertEqual(delegation_instructions({'name': 'engineer'}, tools),
                             'Configured engineer; ')

    def test_completion_prompts_keep_actionable_findings_in_the_workflow(self):
        from popot_agents.prompts import render_prompt
        coordinator = render_prompt('workflow/coordinator')
        contract = render_prompt('reporting/result_contract', artifact_count_limit=16,
                                 artifact_byte_limit=24000, artifact_total_byte_limit=1000000)
        final = render_prompt('reporting/final', result_contract=contract)
        for prompt in (coordinator, contract, final):
            self.assertIn('remaining_work', prompt)
            self.assertIn('in-scope', prompt)
        self.assertIn('stale published', coordinator)
        self.assertIn('Do not offer', contract)

    def test_delegated_review_completion_is_scoped_to_its_assignment(self):
        from popot_agents.prompts import render_prompt
        reviewer = render_prompt('delegation/reviewer')
        checkpoint = render_prompt('review/checkpoint_instructions')
        coordinator = render_prompt('workflow/coordinator')
        contract = render_prompt('reporting/result_contract', artifact_count_limit=16,
                                 artifact_byte_limit=24000, artifact_total_byte_limit=1000000)
        final = render_prompt('reporting/final', result_contract=contract)
        self.assertIn('For a delegated review-only assignment', reviewer)
        self.assertIn('completed', reviewer)
        self.assertIn('findings in answer and evidence', reviewer)
        self.assertIn('your assigned review', checkpoint)
        self.assertIn('acceptance of your assigned deliverables', coordinator)
        self.assertIn('A delegated result describes only its assigned deliverables', contract)
        self.assertIn('assigned deliverables', final)
        self.assertIn('parent owns unresolved implementation and acceptance work', contract)
        self.assertIn('verification_status=failed', contract)
        self.assertIn('verification_status=passed', contract)
        self.assertIn('verification_status', reviewer)
        for prompt in (contract, final.removesuffix(contract).strip(), coordinator):
            self.assertIn('owned by your assignment', prompt)
            self.assertIn('another owner', prompt)

    def test_publication_freshness_and_readiness_have_explicit_owners(self):
        from popot_agents.prompts import render_prompt
        coordinator = render_prompt('workflow/pr_coordinator')
        contract = render_prompt('reporting/result_contract', artifact_count_limit=16,
                                 artifact_byte_limit=24000, artifact_total_byte_limit=1000000)
        self.assertIn('existing PR', coordinator)
        self.assertIn('publication owner', coordinator)
        self.assertIn('existing verified-revision and test claims', coordinator)
        self.assertIn('checks actually observed on that SHA', coordinator)
        self.assertIn('read back the PR body and head together', coordinator)
        self.assertIn('Carry this obligation into continuations', coordinator)
        self.assertIn('Do not create a publication solely', coordinator)
        self.assertIn('delegated implementer', contract)
        self.assertIn('verification owner still owes review or QA', contract)

    def test_workflow_budget_keeps_verification_inside_the_original_deadline(self):
        from popot_agents.prompts import render_prompt
        budget = json.dumps({'workflow_seconds_remaining': 900,
                             'implementation_seconds_remaining': 0,
                             'verification_reserve_seconds': 900,
                             'implementation_limited': True,
                             'verification_started': False})
        prompt = render_prompt('workflow/budget', budget=budget)
        self.assertIn(budget, prompt)
        self.assertIn('checkpoint', prompt)
        self.assertIn('independent review and QA', prompt)
        self.assertIn('original workflow deadline', prompt)
        self.assertIn('not a passing verdict', prompt)
        self.assertIn('Do not start optional implementation', prompt)
        self.assertIn('null implementation_seconds_remaining with implementation_limited=false', prompt)
        self.assertIn('do not report the expired initial window as a blocker', prompt)

    def test_last_coordinator_turn_can_delegate_remaining_verification(self):
        from popot_agents.prompts import render_prompt
        prompt = render_prompt('workflow/coordinator')
        self.assertIn('last coordinator turn', prompt)
        self.assertIn('await_tasks preserves the same coordinator turn', prompt)
        self.assertIn('shared deadline, call limits and setup checks', prompt)
        self.assertNotIn('no new child starts then', prompt)

    def test_delegation_distinguishes_reused_results_and_startup_failures(self):
        from popot_agents.prompts import render_prompt
        prompt = render_prompt('delegation/instructions', role='planner', review_routing='')
        self.assertIn('continuation_skipped=true', prompt)
        self.assertIn('new task without session_id', prompt)
        self.assertIn('rejected before a child session exists', prompt)
        self.assertIn('not a worker startup failure', prompt)
        self.assertIn('completed review does not certify merge readiness', prompt)

    def test_result_reporting_preserves_uncertainty_in_missing_receipts(self):
        from popot_agents.prompts import render_prompt
        contract = render_prompt('reporting/result_contract', artifact_count_limit=16,
                                 artifact_byte_limit=24000, artifact_total_byte_limit=1000000)
        self.assertIn('Read the available tool receipts before summarizing child progress', contract)
        self.assertIn('missing or truncated evidence', contract)
        self.assertIn('does not prove a check never ran', contract)
