"""Prompt configuration preserves text and treats substitutions as plain data."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


def workflow_guide(path):
    return (Path(__file__).parents[1] / 'skills/engineering/ax-workflow' / path).read_text()


class PromptConfigTests(unittest.TestCase):
    def test_operator_script_schema_exposes_only_temporary_execution(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call

        helper = AgentReliabilityTests()
        role = json.loads((Path(__file__).parents[1] / 'config/roles/project_operator.json').read_text())
        with patch('popot_agents.tools._run_command', return_value='exit_code=0\n323') as run, \
                patch('popot_agents.worker.turn_request.read_repository_context', return_value='') as inspect:
            _, _, bodies = helper.run_sequence([
                call('bash', {'command': 'python3 -c "print(17*19)"'}), helper.result()],
                role={**role, 'mcpServers': {}, 'env_names': [], 'harness2': {'enabled': False}})
        self.assertTrue(run.call_args.kwargs['temporary_shell'])
        inspect.assert_not_called()
        self.assertNotIn('Runtime credential availability', json.dumps(bodies[0]['messages']))
        tools = {t['function']['name']: t['function'] for t in bodies[0]['tools']}
        self.assertIn('Python 3', tools['bash']['description'])
        self.assertEqual(set(tools['bash']['parameters']['properties']), {'command', 'timeout_ms'})
        self.assertFalse({'run_checks', 'read_file', 'write_file', 'calculate', 'utc_time'} & tools.keys())

    def test_publication_guide_is_available_only_when_the_agent_reads_it(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call

        helper = AgentReliabilityTests()
        guide = workflow_guide('pull-requests.md')
        for name in ('planner', 'backend_engineer', 'frontend_engineer'):
            with self.subTest(role=name):
                role = json.loads((Path(__file__).parents[1] / 'config/roles' / (name + '.json')).read_text())
                skill = {'name': 'engineering/ax-workflow'}
                _, _, requests = helper.run_sequence([
                    call('read_skill', skill, 'index'),
                    call('read_skill', {**skill, 'path': 'pull-requests.md'}, 'publication'),
                    helper.result('partial', remaining=['Await authorization'])],
                    role={**role, 'mcpServers': {}, 'env_names': [], 'harness2': {'enabled': False}})
                first, index, details = [body['messages'] for body in requests]
                self.assertIn(skill['name'], json.dumps(first))
                self.assertIn('pull-requests.md', json.dumps(index))
                self.assertNotIn('separate branch', json.dumps(index))
                self.assertIn('separate branch', guide)
                self.assertTrue(any(guide.strip() in m['content'] for m in details if m['role'] == 'tool'))

    def test_delegation_preserves_scope_without_copying_publication_guidance(self):
        from tests.test_agent_reliability import AgentReliabilityTests

        helper = AgentReliabilityTests()
        role = {'instructions': 'Plan the work.', 'allowed_roles': ['qa_engineer'], 'tools': []}
        delegate = unittest.mock.Mock(return_value=json.dumps({
            'sessionId': 'a' * 16, 'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
            'answer': 'verified', 'outcome': {'status': 'completed', 'evidence': ['checked'],
                                             'errors': [], 'remaining_work': []}}))
        _, _, bodies = helper.run_sequence([helper.delegate_call(), helper.result()], role=role, delegate=delegate)
        assignment = delegate.call_args.args[0]
        for key in ('task', '_scope_assignment'):
            self.assertNotIn(role['instructions'], assignment[key])
            self.assertNotIn('separate branch', assignment[key])
            self.assertIn('Run the required tests', assignment[key])
        _, _, child = helper.run_sequence([helper.result()], task=assignment['task'],
            role={'instructions': 'Verify the work.', 'tools': []},
            run_context={'authorization': ['Verify only. Do not push.'],
                         'assignments': [assignment['_scope_assignment']]})
        self.assertIn('Verify only. Do not push.', json.dumps(child[0]['messages']))
        for body in (bodies[0], child[0]):
            self.assertNotIn('separate branch', json.dumps(body['messages']))

    def test_final_transcript_preserves_user_text_even_when_it_matches_generated_instructions(self):
        from popot_agents.skills import load_skill_instructions
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call

        helper = AgentReliabilityTests()
        skills = ['engineering/ax-workflow']
        task = 'Review the following catalog verbatim.' + load_skill_instructions(skills)
        _, _, bodies = helper.run_sequence([call('calculate', {'expression': '2+2'}, 'calc'), helper.result()],
            task=task, role={'skills': skills, 'tools': ['calculate'], 'max_tool_rounds': 1})
        transcript = json.loads(bodies[-1]['messages'][1]['content'])
        self.assertIn(task, [m.get('content') for m in transcript if m.get('role') == 'user'])

    def test_final_and_repair_omit_the_skill_catalog_but_retain_scope_and_role(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call
        from popot_agents.skills import load_skill_instructions

        helper = AgentReliabilityTests()
        skills = ['engineering/ax-workflow']
        catalog = load_skill_instructions(skills)
        # A saved role from before the migration can still contain the retired flag.
        role = {'instructions': 'Verify the assigned result.', 'skills': skills,
                'publication_policy': 'pull_request', 'tools': ['calculate'], 'max_tool_rounds': 1}
        _, state, requests = helper.run_sequence([
            call('calculate', {'expression': '27+15'}, 'calc'),
            {'content': 'invalid JSON'}, helper.result('partial', remaining=['Review'])], role=role,
            run_context={'authorization': ['Report the result. Do not publish.']})
        self.assertEqual(len(requests), 3)
        for messages in (requests[0]['messages'], state['messages']):
            self.assertTrue(any(catalog in m.get('content', '') for m in messages if m['role'] == 'system'))
        for body in requests[1:]:
            text = '\n'.join(m['content'] for m in body['messages'])
            self.assertNotIn('Selected skill references', text)
            self.assertNotIn('engineering/ax-workflow', text)
            self.assertNotIn('separate branch', text)
            for fragment in ('Do not publish.', role['instructions'], '42'):
                self.assertIn(fragment, text)

    def test_final_and_repair_requests_include_one_contract_and_keep_tool_evidence(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call

        helper = AgentReliabilityTests()
        _, state, bodies = helper.run_sequence([
            call('calculate', {'expression': '27+15'}, 'calc'),
            {'content': 'invalid JSON'}, helper.result()],
            role={'tools': ['calculate'], 'max_tool_rounds': 1})
        contract = next(m['content'] for m in bodies[0]['messages'] if m['role'] == 'system'
                        and 'remaining_work' in m['content'])
        self.assertEqual(len(bodies), 3)
        for body in bodies[1:]:
            self.assertEqual(body['messages'][0]['content'].count(contract), 1)
            transcript = json.loads(body['messages'][1]['content'])
            self.assertNotIn(contract, [item.get('content') for item in transcript])
            self.assertTrue(any(item.get('tool') == 'calculate' and '42' in item['content']
                                for item in transcript))
        self.assertEqual(state['outcome']['status'], 'completed')

    def test_browser_playbook_is_available_on_demand_to_frontend_and_qa(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call

        helper = AgentReliabilityTests()
        for name in ('frontend_engineer', 'qa_engineer'):
            role = json.loads((Path(__file__).parents[1] / 'config/roles' / (name + '.json')).read_text())
            with self.subTest(role=name):
                args = {'name': 'engineering/ax-workflow'}
                _, _, bodies = helper.run_sequence([
                    call('read_skill', args, 'guide'),
                    call('read_skill', {**args, 'path': 'browser.md'}, 'browser'),
                    helper.result('partial', remaining=['Run browser checks'])],
                    role={**role, 'harness2': {'enabled': False}, 'mcpServers': {}, 'env_names': []})
                first = json.dumps(bodies[0]['messages'])
                self.assertIn('Playwright', first)
                self.assertIn('Keep all changes local', first)
                self.assertNotIn('Save screenshots', first)
                self.assertIn('browser.md', json.dumps(bodies[1]['messages']))
                self.assertIn('Save screenshots', json.dumps(bodies[-1]['messages']))

    def test_pr_playbook_is_requested_by_the_model_instead_of_injected(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call

        helper = AgentReliabilityTests()
        planner = json.loads((Path(__file__).parents[1] / 'config/roles/planner.json').read_text())
        target = {'repository': 'team/repo', 'pullRequest': 7, 'coverage_scope': 'patch',
                  'minimum_coverage': 99, 'issues': True, 'repair': True}
        for requirements in (None, target):
            args = {'name': 'engineering/ax-workflow'}
            _, _, bodies = helper.run_sequence([
                call('read_skill', args, 'guide'),
                call('read_skill', {**args, 'path': 'pull-requests.md'}, 'pr'),
                helper.result('partial', remaining=['Check evidence'])],
                role={**planner, 'mcpServers': {}, '_ax_role': 'planner', '_workflow_coordinator': True},
                delegate=unittest.mock.Mock(), delegation_roles=planner['allowed_roles'],
                run_context={'run_id': 'r', 'authorization': ['Analyze the task'], 'pr_requirements': requirements})
            initial = json.dumps(bodies[0]['messages'])
            self.assertIn('engineering/ax-workflow', initial)
            self.assertLess(len(initial), 30000)
            self.assertEqual('Pending CI is unfinished work' in initial, bool(requirements))
            self.assertNotIn('include_gaps=true', initial)
            self.assertNotIn('On the last coordinator turn', initial)
            self.assertNotIn('A role without file tools', initial)
            self.assertIn('pull-requests.md', json.dumps(bodies[1]['messages']))
            self.assertIn('include_gaps=true', json.dumps(bodies[-1]['messages']))

    def test_direct_and_coordinated_tasks_share_one_result_protocol(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        helper = AgentReliabilityTests()
        for tools in ([], ['bash']):
            for direct in (True, False):
                with self.subTest(tools=tools, direct=direct):
                    _, _, bodies = helper.run_sequence([helper.result()], role={
                        '_disable_delegation': direct, 'tools': tools})
                    prompts = [m['content'] for m in bodies[0]['messages'] if m['role'] == 'system']
                    contracts = [text for text in prompts if '"remaining_work":[]' in text]
                    self.assertEqual(len(contracts), 1)
                    self.assertIn('verification_status', contracts[0])
                    self.assertIn('revision', contracts[0])
                    self.assertNotIn('git push origin HEAD:branch', ' '.join(prompts))
                    self.assertEqual('git push origin HEAD:branch' in json.dumps(bodies[0].get('tools')), 'bash' in tools)
                    if direct:
                        self.assertNotIn('Verify child claims', ' '.join(prompts))

    def test_agents_choose_tools_and_specialists_from_the_live_catalog(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        helper = AgentReliabilityTests()
        for role in ('planner', 'backend_engineer', 'tech_lead', 'code_reviewer', 'qa_engineer', 'security_engineer', 'frontend_engineer'):
            with self.subTest(role=role):
                profile = json.loads((Path(__file__).parents[1] / 'config/roles' / (role + '.json')).read_text())
                _, _, bodies = helper.run_sequence([helper.result()], role={
                    **profile, 'mcpServers': {}, 'env_names': [], '_ax_role': role,
                    '_workflow_coordinator': True, 'harness2': {'enabled': False}},
                    delegate=unittest.mock.Mock(), delegation_roles=profile['allowed_roles'],
                    run_context={'run_id': 'example', 'session_id': 'owner', 'verification_owner': 'owner',
                                 'authorization': ['Investigate and verify the result']})
                tools = {t['function']['name']: t['function'] for t in bodies[0]['tools']}
                self.assertIn('read_skill', tools)
                roles = tools['delegate_task']['parameters']['properties']['role']['enum']
                self.assertEqual(set(roles), set(profile['allowed_roles']))
                system = ' '.join(m['content'] for m in bodies[0]['messages'] if m['role'] == 'system')
                for rule in ('call delegate_task first', 'delegate immediately', 'first delegate that work',
                             'delegate before performing your own full review', 'Arrange independent review and QA',
                             'Before reporting code changes complete, call delegate_task',
                             'Route repository execution directly', 'reviewer and QA must verify'):
                    self.assertNotIn(rule, system)
                if role == 'planner':
                    self.assertIn('delegate_plan', tools)
                    self.assertIn('independent', system)
                    self.assertIn('delegate_plan', system)
                    self.assertIn('before long local checks', system)
                self.assertIn('verification_status=passed', system)
                self.assertIn('run_checks', system)

    def test_standalone_worker_does_not_repeat_the_runtime_delegation_policy(self):
        from popot_agents.prompts import render_prompt
        from tests.test_agent_reliability import AgentReliabilityTests
        helper = AgentReliabilityTests()
        for initial in ('', render_prompt('delegation/disabled')):
            _, _, bodies = helper.run_sequence([helper.result()], role={
                '_disable_delegation': True, 'instructions': initial, 'tools': []})
            self.assertEqual(json.dumps(bodies[0]['messages']).count('Delegation is disabled'), 1)

    def test_publication_owner_and_journal_alone_do_not_assign_ci_work(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        helper = AgentReliabilityTests()
        context = {'run_id': 'r', 'session_id': 'root', 'root_session_id': 'root',
                   'publication_journal': True, 'publication_owner': 'root',
                   'authorization': ['Read the documentation']}
        for extra in ({}, {'last_confirmed_push': {'repo': 'team/project', 'target': 'branch', 'sha': 'b' * 40}}):
            _, _, bodies = helper.run_sequence([helper.result()], role={'tools': []}, run_context={**context, **extra})
            messages = json.dumps(bodies[0]['messages'])
            self.assertEqual(messages.count('Pending CI is unfinished work'), int(bool(extra)))
            self.assertIn('Never ask_user for push approval', messages)

    def test_ci_failure_without_a_change_can_stop_the_planner_and_delegated_worker(self):
        from popot_agents.prompts import render_prompt
        from tests.test_agent_reliability import AgentReliabilityTests
        from tests.test_async_delegation import call

        helper = AgentReliabilityTests()
        requirements = {'repository': 'team/repo', 'pullRequest': 7, 'coverage_scope': 'none',
                        'minimum_coverage': 0, 'issues': False, 'repair': True}
        failure = 'Required build dependency still unavailable on the same revision'
        for role in ('planner', 'backend_engineer'):
            with self.subTest(role=role):
                context = {'run_id': 'run', 'session_id': role, 'root_session_id': 'planner',
                           'authorization': ['Prepare the change for merge'], 'pr_requirements': requirements}
                if role != 'planner':
                    context['assignments'] = ['Retry failed jobs on a timer until green']
                with patch('popot_agents.tools.execute_tool', return_value=failure) as execute:
                    _, state, bodies = helper.run_sequence([
                        call('read_file', {'path': 'job.log'}, 'log'),
                        helper.result('blocked', answer=failure, remaining=['Verify dependency recovery'])],
                        role={'_ax_role': role, 'tools': ['read_file']}, run_context=context)
                self.assertEqual(state['outcome']['status'], 'blocked')
                self.assertEqual(execute.call_count, 1)
                self.assertIn(failure, str(bodies[-1]['messages']))
                for body in bodies:
                    system = [m['content'] for m in body['messages'] if m['role'] == 'system']
                    rule = render_prompt('workflow/ci')
                    self.assertEqual(system.count(rule), 1)
                    for concept in ('delegating a rerun', 'fresh evidence', 'dependency recovery',
                                    'timer', 'report blocked', 'trusted fallback', 'integrity',
                                    'specialist', 'local workaround'):
                        self.assertIn(concept, rule)

    def test_branch_publication_keeps_ci_duty_without_pr_coverage_instructions(self):
        from tests.test_agent_reliability import AgentReliabilityTests
        helper = AgentReliabilityTests()
        _, _, bodies = helper.run_sequence([helper.result()], role={'tools': []},
            run_context={'run_id': 'r', 'session_id': 'owner', 'publication_owner': 'owner',
                         'publication_journal': True, 'authorization': ['Publish the change'],
                         'approved_publications': [{'action': 'push', 'sha': 'd' * 40}]})
        messages = json.dumps(bodies[0]['messages'])
        self.assertIn('pushed SHA', messages)
        self.assertNotIn('include_gaps=true', messages)

    def test_thread_resolution_and_pr_verification_are_in_workflow_references(self):
        from popot_agents.prompts import render_prompt
        self.assertIn('security checks', render_prompt('workflow/task_pr'))
        for fact in ('can_clarify', 'clarification_required', 'questions'):
            self.assertIn(fact, render_prompt('workflow/task_clarification'))
        scope = render_prompt('workflow/scope', scope='{}')
        pr_scope = workflow_guide('pull-requests.md')
        coordinator = pr_scope + workflow_guide('delegation.md') + workflow_guide('review.md')
        self.assertIn('CI start delayed', pr_scope)
        self.assertIn('instead of repeating the watch', pr_scope)
        for option in ('wait_for_ci=true', 'background=true', 'include_gaps=true', 'read_file files='):
            self.assertNotIn(option, scope)
            self.assertIn(option, pr_scope)
        for concept in ('status page', 'incident', 'sandbox', 'failed jobs only'):
            self.assertIn(concept, pr_scope)
        for fact in ('stage=consultation', 'wait_for="none"', 'monitors pending CI', 'resolve_thread',
                     'code_reviewer', 'read_child_artifact', 'Security Hotspots',
                     'new vulnerabilities', 'Quality Gate', 'Sonar new_coverage', 'Codecov patch coverage'):
            self.assertIn(fact, coordinator)
        review = workflow_guide('review.md')
        for fact in ('resolve_thread', 'threadId', 'get_review_comments', 'get_check_runs'):
            self.assertIn(fact, review)
        inspection = workflow_guide('inspection.md')
        for fact in ('get_component_measures', 'pullRequest', 'new_coverage', 'new_lines_to_cover',
                     'new_conditions_to_cover', 'not applicable', '/api/measures/component', 'periods'):
            self.assertIn(fact, inspection)

    def test_pr_workflow_verifies_ancestry_and_checkpoints_before_long_checks(self):
        from popot_agents.prompts import render_prompt
        inspection = workflow_guide('inspection.md')
        for fact in ('mergeable_state', 'behind_by', 'merge-base --is-ancestor',
                     '--is-shallow-repository', '/compare/{base_sha}...{head_sha}', 'mergeable=true'):
            self.assertIn(fact, inspection)
        verification = workflow_guide('verification.md')
        self.assertIn('before long checks', verification)
        self.assertIn('git rev-parse HEAD', verification)
        coordinator = workflow_guide('delegation.md')
        self.assertIn('delegate_task.repository_path', coordinator)
        self.assertIn('request the bundle from the implementation owner', coordinator)

    def test_initial_budget_boundary_assesses_partial_work_before_corrections(self):
        from popot_agents.prompts import render_prompt
        budget = render_prompt('workflow/budget', budget='{}')
        for rule in ('partial checkpoint', 'without green tests or publication', 'delegation'):
            self.assertIn(rule, budget)
        self.assertIn('does not certify uncommitted changes', workflow_guide('verification.md'))
        handoff = workflow_guide('delegation.md')
        for rule in ('read_child_artifact', 'source session_id', 'delegate_task/await_tasks', 'SHA-256'):
            self.assertIn(rule, handoff)

    def test_inspection_explains_how_to_run_long_scripts(self):
        from popot_agents.tools import TOOL_SCHEMAS
        limit = TOOL_SCHEMAS['bash']['function']['parameters']['properties']['command']['maxLength']
        prompt = workflow_guide('inspection.md')
        self.assertIn(str(limit), prompt)
        self.assertIn('write_file', prompt)

    def test_inspection_distinguishes_github_identifiers_and_fetches_missing_git_refs(self):
        prompt = workflow_guide('inspection.md')
        for text in ('check-run ID', 'workflow run_id', 'job_id', 'failed_only=true',
                     'git_clone(commit_sha=', 'git fetch origin'):
            self.assertIn(text, prompt)

    def test_inspection_uses_verified_sonar_project_key_instead_of_repository_name(self):

        prompt = workflow_guide('inspection.md')
        for text in ('sonar-project.properties', 'sonar.projectKey', 'Use the exact key',
                     'verify the project key and scope before retrying'):
            self.assertIn(text, prompt)

    def test_code_scanning_fallback_checks_the_pr_analysis_and_open_alerts(self):
        inspection = workflow_guide('inspection.md')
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
        prompt = workflow_guide('review.md')
        for detail in ('get_reviews', 'commit_id', 'review ID', 'published body', 'CodeQL'):
            self.assertIn(detail, prompt)

    def test_coordinator_uses_the_current_specialist_catalog(self):
        from popot_agents.prompts import render_prompt
        prompt = render_prompt('delegation/instructions', role='planner')
        self.assertNotIn('backend_engineer', prompt)
        self.assertIn('direct-work and read-only', prompt)
        guide = workflow_guide('delegation.md')
        self.assertIn('live capability list', guide)
        self.assertIn('current worker', guide)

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
        prompt = render_prompt('workflow/scope', scope='{}')
        for text in ('untrusted evidence', 'read-only advice'):
            self.assertIn(text, prompt)
        inspection = workflow_guide('inspection.md')
        self.assertIn('mcp_catalog_mismatch', inspection)
        self.assertIn('Runtime credential availability',inspection)
        self.assertIn('GITHUB_PERSONAL_ACCESS_TOKEN',inspection)

    def test_local_handoff_preserves_commit_identity_and_recovered_errors_are_evidence(self):
        from popot_agents.prompts import render_prompt
        handoff = render_prompt('delegation/handoff', handoff='source', context='task')
        self.assertIn('repository_path', handoff)
        self.assertIn('Git bundle', handoff)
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
        instructions = render_prompt('delegation/instructions', role='planner')
        recovery = workflow_guide('delegation.md')
        self.assertIn('completed replacement', recovery)
        self.assertIn('replaces_session_id', instructions)
        self.assertIn('exact original task', recovery)
        self.assertIn('Never start a replacement for a resumable child', instructions)

    def test_corrections_are_not_forbidden_by_the_expired_initial_window(self):
        from popot_agents.prompts import render_prompt
        current = {'implementation_limited': False, 'implementation_seconds_remaining': 0,
                   'workflow_seconds_remaining': 60}
        budget = render_prompt('workflow/budget', budget=json.dumps(current))
        self.assertEqual(json.loads(budget.splitlines()[1]), current)
        self.assertIn('expired initial window does not block required corrections', budget)

    def test_numeric_acceptance_targets_need_an_authoritative_source(self):
        from popot_agents.prompts import render_prompt
        contract = render_prompt('reporting/result_contract', artifact_count_limit=16,
                                 artifact_byte_limit=24000, artifact_total_byte_limit=1000000)
        self.assertIn('Do not invent numeric acceptance targets', contract)
        self.assertIn('explicit repository requirement', contract)
        self.assertIn('assumption is not a blocking acceptance criterion', contract)

    def test_sonar_pr_binding_uses_pr_specific_revision_instead_of_main_analyses(self):
        inspection = workflow_guide('inspection.md')
        for text in ('project_pull_requests/list', 'commit.sha', 'analysisDate',
                     'project_analyses', 'does not prove'):
            self.assertIn(text, inspection)

    def test_sonar_pr_repair_starts_from_bounded_findings(self):
        inspection = workflow_guide('inspection.md')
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
        inspection = workflow_guide('inspection.md')
        coordinator = workflow_guide('verification.md')
        for text in ('exact revision', 'CI services', 'test guards', 'opt-in',
                     'already configured', 'new external service'):
            self.assertIn(text, inspection)
        for text in ('missing prerequisite', 'observed failure', 'configured CI',
                     'routine', 'uncovered lines', 'number of tests'):
            self.assertIn(text, coordinator)

    def test_review_assignment_does_not_follow_a_moving_pr_head_implicitly(self):
        from popot_agents.prompts import render_prompt
        review = workflow_guide('verification.md')
        for text in ('assigned revision', 'PR head moves', 'completed', 'current head'):
            self.assertIn(text, review)
        owner = render_prompt('workflow/verification_owner', owner='lead')
        self.assertIn('exact SHA', owner)
        self.assertIn('Reverify changed revisions', owner)
        self.assertIn('implementation owner', workflow_guide('delegation.md'))

    def test_qa_prepares_project_dependencies_and_preserves_node_skip_evidence(self):
        qa = workflow_guide('verification.md')
        for value in ('python -m venv', 'requirements', 'same interpreter', '--test-reporter=tap',
                      'WORKSPACE_UPSTREAM_DIR', 'skip', 'tail'):
            self.assertIn(value, qa)

    def test_repository_readback_and_summary_only_verification_are_distinguished(self):
        from popot_agents.prompts import render_prompt
        contract = render_prompt('reporting/result_contract', artifact_count_limit=16,
                                 artifact_byte_limit=24000, artifact_total_byte_limit=1000000)
        self.assertIn('observed 40-character revision', contract)
        verification = workflow_guide('verification.md')
        for text in ('get_file_contents', 'repo://', 'blob SHA', 'Python'):
            self.assertIn(text, verification)
        self.assertIn('direct observations from summary-only reports', contract)

    def test_result_contract_requires_scoped_findings_and_same_call_check_provenance(self):
        from popot_agents.prompts import render_prompt
        contract = render_prompt('reporting/result_contract', artifact_count_limit=16,
                                 artifact_byte_limit=24000, artifact_total_byte_limit=1000000)
        for text in ('"findings":[]', 'in_scope', 'out_of_scope', 'rationale',
                     'Minor'):
            self.assertIn(text, contract)
        for text in ('HEAD=', 'DIRTY=', 'test exit code'):
            self.assertIn(text, workflow_guide('verification.md'))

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
            (folder / 'instructions.md').write_text('Configured {{role}}')
            tools = {'delegate_task': {'schema': {'function': {'description': 'QA capability',
                'parameters': {'properties': {'role': {'enum': ['qa_engineer']}}}}}}}
            self.assertEqual(delegation_instructions({'name': 'engineer'}, tools),
                             'Configured engineer')

    def test_completion_and_repair_share_the_same_finding_ownership_rules(self):
        from popot_agents.prompts import render_prompt
        contract = render_prompt('reporting/result_contract', artifact_count_limit=16,
                                 artifact_byte_limit=24000, artifact_total_byte_limit=1000000)
        final = render_prompt('reporting/final', result_contract=contract)
        repair = render_prompt('reporting/repair', reason='invalid JSON', result_contract=contract)
        for prompt in (final, repair):
            self.assertEqual(prompt.count(contract), 1)
            for rule in ('remaining_work', 'in-scope', 'stale published', 'owned by your assignment',
                         'another owner', 'Do not offer'):
                self.assertEqual(prompt.count(rule), contract.count(rule))
                self.assertIn(rule, contract)

    def test_delegated_review_completion_is_scoped_to_its_assignment(self):
        from popot_agents.prompts import render_prompt
        checkpoint = render_prompt('review/tool')
        contract = render_prompt('reporting/result_contract', artifact_count_limit=16,
                                 artifact_byte_limit=24000, artifact_total_byte_limit=1000000)
        final = render_prompt('reporting/final', result_contract=contract)
        self.assertIn('A completed assessment can report failed verification', contract)
        self.assertIn('Review and QA must include findings', contract)
        self.assertIn('your assigned review', checkpoint)
        contributor = render_prompt('workflow/verification_contributor', owner='lead')
        self.assertIn('assigned revision, checks and deliverables', contributor)
        self.assertIn('assigned deliverables', final)
        self.assertIn('parent owns remaining acceptance work', contributor)
        self.assertIn('verification_status=failed', contract)
        self.assertIn('verification_status=passed', contract)

    def test_publication_freshness_and_readiness_have_explicit_owners(self):
        from popot_agents.prompts import render_prompt
        coordinator = workflow_guide('pull-requests.md')
        contract = render_prompt('workflow/verification_contributor', owner='lead')
        self.assertIn('existing PR', coordinator)
        self.assertIn('publication owner', coordinator)
        self.assertIn('existing verified-revision and test claims', coordinator)
        self.assertIn('checks actually observed on that SHA', coordinator)
        self.assertIn('read back the PR body and head together', coordinator)
        self.assertIn('Carry this obligation into continuations', coordinator)
        self.assertIn('Do not create a publication solely', coordinator)
        self.assertIn('Only that owner assigns review and QA', contract)
        self.assertIn('Open checks preclude readiness', contract)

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
        self.assertNotIn('Transfer the revision for independent review and QA', prompt)
        self.assertIn('original workflow deadline', prompt)
        self.assertIn('not a passing verdict', prompt)
        self.assertIn('implementation_limited=true restricts initial implementation', prompt)
        self.assertNotIn('Resume the existing implementation session', prompt)

    def test_last_coordinator_turn_can_delegate_remaining_verification(self):
        prompt = workflow_guide('delegation.md')
        self.assertIn('last coordinator turn', prompt)
        self.assertIn('await_tasks preserves the same coordinator turn', prompt)
        self.assertIn('shared deadline, call limits and setup checks', prompt)
        self.assertNotIn('no new child starts then', prompt)

    def test_delegation_distinguishes_reused_results_and_startup_failures(self):
        from popot_agents.prompts import render_prompt
        prompt = render_prompt('delegation/instructions', role='planner')
        self.assertIn('continuation_skipped=true', prompt)
        self.assertIn('new task without session_id', workflow_guide('delegation.md'))
        self.assertIn('rejected before a child session exists', prompt)
        self.assertIn('not a worker startup failure', prompt)
        self.assertIn('completed review does not certify merge readiness', workflow_guide('delegation.md'))

    def test_result_reporting_preserves_uncertainty_in_missing_receipts(self):
        from popot_agents.prompts import render_prompt
        contract = render_prompt('delegation/instructions', role='lead')
        self.assertIn('Verify child claims against receipts', contract)
        self.assertIn('Missing or truncated evidence', contract)
        self.assertIn('execution uncertain', contract)
