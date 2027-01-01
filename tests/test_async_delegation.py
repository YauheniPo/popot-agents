"""Parents work between fork and join; dependency waits cannot exhaust the pool."""
import json
import threading
import time
import unittest
from unittest.mock import Mock

from tests import test_agent_reliability as reliability
from tests import test_workflow as workflows
from ax_local.tests import test_delegation as delegation
from popot_agents.orchestrator.workflow import WorkflowRun


def call(name, arguments, identifier='call'):
    return {'tool_calls':[{'id':identifier,'function':{'name':name,'arguments':json.dumps(arguments)}}]}


def pending(sid='a'*16, role='qa_engineer'):
    return json.dumps({'sessionId':sid,'role':role,'state':'TASK_STATE_WORKING','pending':True,
        'outcome':{'status':'partial','evidence':[],'errors':[],'remaining_work':['working']}})


class AsyncHarnessTests(unittest.TestCase):
    def test_work_key_identifies_a_pending_deliverable_across_rewording_and_checkpoint(self):
        helper = reliability.AgentReliabilityTests()
        delegate = Mock(side_effect=[pending(), pending('b' * 16)])
        context = {'run_id': 'example', 'authorization': ['Check the billing and shipping reports']}
        first = {'role': 'qa_engineer', 'task': 'Verify the billing report', 'work_key': 'billing'}
        join = call('await_tasks', {'session_ids': ['a' * 16]}, 'join')
        _, state, bodies = helper.run_sequence([call('delegate_task', first), join],
            delegate=delegate, run_context=context)
        again = {**first, 'task': 'Проверь расчёты в отчёте по оплате'}
        independent = {**first, 'task': 'Verify the shipping report', 'work_key': 'shipping'}
        _, state, resumed = helper.run_sequence([call('delegate_task', again, 'again'),
            call('delegate_task', independent, 'other'), join], state=state,
            delegate=delegate, run_context=context)
        self.assertEqual(delegate.call_count, 2)
        self.assertIn('shipping', delegate.call_args.args[0]['task'])
        self.assertNotIn('work_key', delegate.call_args.args[0])
        receipt = next(json.loads(m['content']) for m in state['messages'] if m.get('tool_call_id') == 'again')
        self.assertEqual(receipt['sessionId'], 'a' * 16)
        self.assertFalse(receipt['executed'])
        schema = next(t['function'] for t in bodies[0]['tools'] if t['function']['name'] == 'delegate_task')
        self.assertIn('work_key', schema['parameters']['properties'])
        schema = next(t['function'] for t in resumed[0]['tools'] if t['function']['name'] == 'delegate_task')
        self.assertIn('billing', schema['parameters']['properties']['work_key']['description'])

    def test_work_key_does_not_merge_independent_assignments_or_revisions(self):
        helper = reliability.AgentReliabilityTests()
        for change in ({'work_key': 'shipping'}, {'revision': 'b' * 40}, {'scope': 'whole_task'}):
            with self.subTest(change=change):
                delegate = Mock(side_effect=[pending(), pending('b' * 16)])
                first = {'role': 'qa_engineer', 'task': 'Verify the report', 'work_key': 'billing',
                         'revision': 'a' * 40}
                _, state, _ = helper.run_sequence([call('delegate_task', first, 'one'),
                    call('delegate_task', {**first, **change}, 'two'),
                    call('await_tasks', {'session_ids': ['a' * 16, 'b' * 16]}, 'wait')], delegate=delegate)
                self.assertEqual(delegate.call_count, 2)
                self.assertEqual(len(state['failed_delegations']), 2)

    def test_resumable_implementation_only_requires_continuation_for_its_own_work(self):
        helper = reliability.AgentReliabilityTests()
        role = 'backend_engineer'
        partial = json.dumps({'sessionId': 'a' * 16, 'role': role, 'state': 'TASK_STATE_COMPLETED',
            'resumable': True, 'answer': 'Waiting for fixture', 'outcome': {'status': 'partial',
            'reason': 'agent_reported', 'evidence': ['Reviewed parser'], 'remaining_work': ['Get fixture'], 'errors': []}})
        delegate = Mock(side_effect=[partial, pending('b' * 16, role)])

        def inspect(key, task, identifier):
            return call('delegate_task', {'role': role, 'stage': 'subtask', 'task': task, 'work_key': key,
                                          'revision': 'a' * 40}, identifier)

        _, state, bodies = helper.run_sequence([inspect('parser', 'Check parser edge cases', 'first'),
            inspect('parser', 'Continue checking parser', 'repeat'), inspect('writer', 'Inspect writer', 'second'),
            helper.result('blocked', remaining=['Await fixture'])], delegate=delegate, delegation_roles=(role,),
            role={'_ax_role': 'planner', 'tools': []},
            run_context={'run_id': 'r', 'authorization': ['Inspect parser and writer independently']})
        outputs = {m['tool_call_id']: json.loads(m['content']) for m in bodies[-1]['messages'] if m.get('role') == 'tool'}
        self.assertEqual(outputs['repeat']['code'], 'child_continuation_required')
        self.assertTrue(outputs['second']['pending'])
        self.assertEqual(delegate.call_count, 2)
        self.assertEqual(len(state['failed_delegations']), 2)

    def test_invalid_key_does_not_submit_a_child(self):
        helper = reliability.AgentReliabilityTests()
        delegate = Mock()
        _, _, bodies = helper.run_sequence([call('delegate_task', {
            'role': 'qa_engineer', 'task': 'Check totals', 'work_key': 'bad key'}, 'invalid'),
            helper.result('blocked', remaining=['Correct the key'])], delegate=delegate)
        delegate.assert_not_called()
        self.assertIn('work_key', next(m['content'] for m in bodies[-1]['messages']
                                       if m.get('tool_call_id') == 'invalid'))

    def test_parent_performs_own_tool_after_fork_before_explicit_join(self):
        helper=reliability.AgentReliabilityTests()
        delegate=Mock(return_value=pending())
        _,state,bodies=helper.run_sequence([
            helper.delegate_call(),call('calculate',{'expression':'2+3'},'own'),
            call('await_tasks',{'session_ids':['a'*16],'wait_for':'all'},'join')],delegate=delegate)
        self.assertEqual(len(bodies),3)
        self.assertTrue(any(m.get('role')=='tool' and m.get('content')=='5' for m in state['messages']))
        self.assertEqual(state['await_tasks'],{'session_ids':['a'*16],'wait_for':'all'})
        self.assertEqual(state['outcome']['reason'],'child_pending')

    def test_durable_submission_needs_only_rpc_budget_not_child_execution_budget(self):
        helper=reliability.AgentReliabilityTests();delegate=Mock(return_value=pending())
        _,state,_=helper.run_sequence([helper.delegate_call(),
            call('await_tasks',{'session_ids':['a'*16]},'join'),helper.result('blocked')],delegate=delegate,timeout=60,
            run_context={'authorization':['task'],'assignments':[],'can_delegate':True})
        delegate.assert_called_once()
        self.assertEqual(state['outcome']['reason'],'child_pending')

    def test_repeated_pending_subtask_keeps_the_original_child_and_does_not_start_another(self):
        helper=reliability.AgentReliabilityTests();delegate=Mock(return_value=pending())
        _,state,_=helper.run_sequence([helper.delegate_call(),helper.delegate_call(),
            call('await_tasks',{'session_ids':['a'*16]},'join')],delegate=delegate)
        delegate.assert_called_once()
        self.assertEqual(state['failed_delegations'][0][1]['session_id'],'a'*16)
        self.assertTrue(state['failed_delegations'][0][1]['pending'])

    def test_final_answer_cannot_finish_while_a_child_is_running(self):
        helper=reliability.AgentReliabilityTests()
        _,state,bodies=helper.run_sequence([helper.delegate_call(),helper.result()],delegate=Mock(return_value=pending()))
        self.assertEqual(len(bodies),2)
        self.assertEqual(state['outcome']['reason'],'child_pending')

    def test_child_wait_does_not_consume_a_coordinator_turn(self):
        policy={**workflows.POLICY,'max_turns':1}
        run=WorkflowRun(policy,'task');run.begin()
        result={'answer':'waiting','outcome':{'status':'partial','reason':'child_pending',
            'evidence':[],'errors':[],'remaining_work':['await child']}}
        checkpoint={'messages':[],'failed_delegations':[[['qa_engineer','test'],
            {'pending':True,'session_id':'a'*16}]],'await_tasks':{'session_ids':['a'*16],'wait_for':'all'}}
        self.assertIsNone(run.record(result,checkpoint))
        run.begin()
        self.assertEqual(run.meta['turns'],1)
        self.assertIsNone(run.record(result,checkpoint))


class AsyncServiceTests(unittest.TestCase):
    setUp=delegation.DelegationTests.setUp
    send=delegation.DelegationTests.send
    wait_task=delegation.DelegationTests.wait_task

    def test_sibling_receives_only_recent_matching_pr_results(self):
        from datetime import datetime, timezone

        revision = 'a' * 40
        target = {'repository': 'owner/project', 'pullRequest': 12, 'coverage_scope': 'patch',
                  'minimum_coverage': 100, 'issues': True, 'repair': True}
        contexts = {}
        self.roles['backend_engineer']['tools'] = ['pr_readiness']

        def callback(chat, task):
            contexts[task] = self.service.turn_context(chat.session_id)
            if task in ('first', 'invalidate'):
                chat.config['_work_evidence'] = [{
                    'kind': 'pr_readiness', 'tool': 'pr_readiness', 'source': 'tool_result',
                    'status': 'passed' if task == 'first' else 'failed', 'revision': revision,
                    'runId': 'run', 'observedAt': datetime.now(timezone.utc).isoformat(),
                    'revisionSource': 'pr_assessment', 'baseRevision': 'b' * 40,
                    'repository': 'owner/project', 'pullRequest': 12, 'issuesChecked': True,
                    'coverageScope': 'patch', 'minimumCoverage': 100, 'summary': 'ci=passed',
                    'command': 'private', 'outputArtifact': 'private'}]
            return {'answer': 'done', 'outcome': {'status': 'completed', 'revision': revision, 'evidence': ['tested']}}

        self.runner.callback = callback
        with self.service.workflow(self.parent, time.monotonic()+10, max_turns=6,
                                   metadata={'run_id': 'run', 'pr_requirements': target}), self.service.turn(self.parent, 8):
            source = self.send(task='first')['id']
            self.wait_task(source)
            for name, sha in [('different', 'c'*40), ('invalidate', revision), ('after', revision)]:
                task = self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', {'message': {
                    'messageId': name, 'role': 'ROLE_USER', 'parts': [{'text': name}],
                    'metadata': {'revision': sha}}})['task']
                self.wait_task(task['id'])
        self.assertEqual(contexts['different']['dependency_results'], [])
        shared = contexts['invalidate']['dependency_results']
        self.assertEqual([r['sourceSessionId'] for r in shared], [source])
        self.assertEqual(shared[0]['baseRevision'], 'b' * 40)
        self.assertNotIn('private', str(shared))
        self.assertEqual(contexts['after']['dependency_results'], [])

    def test_sibling_receives_only_matching_run_suite_without_private_output(self):
        revision = 'a' * 40
        contexts = {}
        self.roles['backend_engineer']['tools'] = ['run_checks']
        def callback(chat, task):
            contexts[task] = self.service.turn_context(chat.session_id)
            if task == 'first':
                chat.config['_work_evidence'] = [{'kind':'checks','tool':'run_checks','source':'tool_result',
                    'workingTreeClean':True, 'exitCode':0,'status':'passed', 'revision':revision, 'runId':'run',
                    'observedAt':'2026-12-20T08:00:00Z','suiteKey':'b'*64,'summary':'1 passed',
                    'command':'private','outputArtifact':'private'}]
            return {'answer':'done','outcome':{'status':'completed','revision':revision,'evidence':['tested']}}

        self.runner.callback = callback
        with self.service.workflow(self.parent, time.monotonic()+10, max_turns=4, metadata={'run_id':'run'}), \
                self.service.turn(self.parent, 8):
            source = self.send(task='first')['id']
            self.wait_task(source)
            for name, sha in [('same',revision), ('different','c'*40)]:
                task = self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', {'message': {
                    'messageId':name, 'role':'ROLE_USER', 'parts':[{'text':name}],
                    'metadata':{'revision':sha}}})['task']
                self.wait_task(task['id'])
        receipts = contexts['same']['dependency_checks']
        self.assertEqual([r['sourceSessionId'] for r in receipts], [source])
        self.assertNotIn('private', str(receipts))
        self.assertNotIn('dependency_checks', contexts['different'])

    def test_dependency_export_rejects_wrong_revision_and_corrupt_content(self):
        source = 'a' * 16
        job = Mock(config={'_ax_delegation': {'revision': 'b' * 40}}, dependency_artifacts={})
        report = {'sessionId': source, 'outcome': {'revision': 'c' * 40}}
        exports = [[{'name': 'report.txt', 'content': 'changed', 'sha256': '0' * 64}]]
        self.service._dependency_exports(job, [report], exports)
        self.assertIn('artifacts_unavailable', report)
        self.assertFalse(job.dependency_artifacts)
        report = {'sessionId': source, 'outcome': {'revision': 'b' * 40}}
        with self.assertRaises(ValueError):
            self.service._dependency_exports(job, [report], exports)
        self.assertFalse(job.dependency_artifacts)

    def test_dependency_can_read_verified_export_without_inheriting_child_or_prompt_bytes(self):
        import hashlib
        import base64
        text = 'report contents only on demand'
        digest = hashlib.sha256(text.encode()).hexdigest()
        context = {}

        def callback(chat, task):
            if task == 'consume':
                context.update(self.service.turn_context(chat.session_id))
            return {'answer': 'done', 'outcome': {'status': 'completed', 'evidence': ['verified'],
                'artifacts': [{'name': 'report.txt', 'content': text, 'sha256': digest},
                              {'name':'screen.png', 'content':base64.b64encode(b'\x89PNG').decode(),
                               'sha256':hashlib.sha256(b'\x89PNG').hexdigest(), 'encoding':'base64'}]}}

        self.runner.callback = callback
        with self.service.workflow(self.parent, time.monotonic()+8, max_turns=4, metadata={'run_id':'a'*32}), \
                self.service.turn(self.parent, 8):
            source = self.send(task='produce')['id']
            self.wait_task(source)
            task = self.service.dispatch(self.token, 'backend_engineer', 'SendMessage', {'message': {
                'messageId':'consume', 'role':'ROLE_USER', 'parts':[{'text':'consume'}],
                'metadata':{'depends_on':[source]}}})['task']
            self.wait_task(task['id'])
        helper = reliability.AgentReliabilityTests()
        _, state, bodies = helper.run_sequence([
            call('read_child_artifact', {'name': 'report.txt', 'session_id': source}),
            call('read_child_artifact', {'name': 'screen.png', 'session_id':source}, 'image'),
            call('read_child_artifact', {'name': 'report.txt', 'session_id':'b'*16}, 'other'),
            helper.result()], role={'tools': ['read_tool_output']}, run_context=context)
        self.assertNotIn(text, str(bodies[0]))
        self.assertIn(digest, str(bodies[0]))
        result = json.loads(next(m['content'] for m in bodies[-1]['messages'] if m.get('tool_call_id') == 'call'))
        self.assertEqual((result['content'], result['sourceSessionId']), (text, source))
        outputs = {m['tool_call_id']:json.loads(m['content']) for m in bodies[-1]['messages'] if m['role']=='tool'}
        self.assertEqual(outputs['image']['encoding'], 'base64')
        self.assertEqual(base64.b64decode(outputs['image']['content']), b'\x89PNG')
        self.assertTrue(outputs['other']['isError'])
        self.assertNotIn(source, state.get('completed_delegations', {}))

    def test_dependency_prevents_start_until_its_result_and_failure_blocks_without_a_worker(self):
        entered,release=threading.Event(),threading.Event()
        self.addCleanup(release.set)
        def callback(chat,task):
            if task=='first':entered.set();release.wait(2)
            return {'answer':'blocked','outcome':{'status':'blocked','evidence':[],
                'errors':['needs input'],'remaining_work':['resolve prerequisite']}}
        self.runner.callback=callback
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4),self.service.turn(self.parent,5):
            first=self.send(task='first');self.assertTrue(entered.wait(1))
            second=self.service.dispatch(self.token,'backend_engineer','SendMessage',{'message':{
                'messageId':'dependent','role':'ROLE_USER','parts':[{'text':'second'}],
                'metadata':{'depends_on':[first['id']]}}})['task']
            time.sleep(.05)
            self.assertEqual(len(self.runner.chats),1)
            release.set()
            result=self.wait_task(second['id'])
            self.assertEqual(result['metadata']['outcome']['status'],'blocked')
            self.assertFalse(result['metadata']['resumable'])
            self.assertEqual(len(self.runner.chats),1)

    def test_await_any_restores_only_finished_reports_without_waiting_for_sibling(self):
        first_ready,second_release=threading.Event(),threading.Event()
        self.addCleanup(second_release.set)
        def callback(chat,task):
            if task=='first':first_ready.set()
            else:second_release.wait(2)
            return {'answer':task,'outcome':{'status':'completed','evidence':['checked'],
                'errors':[],'remaining_work':[]}}
        self.runner.callback=callback
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4),self.service.turn(self.parent,5):
            first=self.send(task='first')
            second=self.send(task='second',message_id='second')
            self.assertTrue(first_ready.wait(1))
            class Parent:
                def get_checkpoint(inner):return {'messages':[],
                    'await_tasks':{'session_ids':[first['id'],second['id']],'wait_for':'any'},
                    'failed_delegations':[[['backend_engineer',name],{'session_id':sid,'pending':True}]
                        for sid,name in [(first['id'],'first'),(second['id'],'second')]]}
                def restore(inner,history,**options):inner.checkpoint=options['checkpoint']
                runner=type('Runner',(),{'worker_pool':object()})()
                after_turn_calls=0
                def after_turn(inner):
                    inner.after_turn_calls=inner.after_turn_calls+1
                def resume(inner,**options):inner.resume_calls=options['timeout_seconds']
            parent=Parent();started=time.monotonic()
            self.service.await_children(self.parent,parent,[],time.monotonic()+1)
            self.assertLess(time.monotonic()-started,.8)
            self.assertIn(first['id'],parent.checkpoint['completed_delegations'])
            self.assertNotIn(second['id'],parent.checkpoint['completed_delegations'])
            self.assertEqual(parent.checkpoint['failed_delegations'][0][1]['session_id'],second['id'])
            self.assertEqual(parent.after_turn_calls,1)
            self.assertGreater(parent.resume_calls,0)
            second_release.set();self.wait_task(second['id'])

    def test_backend_and_qa_run_concurrently_in_the_same_workflow(self):
        self.roles['tech_lead']['allowed_roles'].append('qa_engineer')
        entered={r:threading.Event() for r in ('backend_engineer','qa_engineer')}
        release=threading.Event();self.addCleanup(release.set)
        def callback(chat,task):
            entered[chat.config['_ax_role']].set();release.wait(2)
            return {'answer':'done','outcome':{'status':'completed'}}
        self.runner.callback=callback
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4),self.service.turn(self.parent,5):
            tasks=[(r,self.send(role=r,message_id=r)) for r in entered]
            try:self.assertTrue(all(e.wait(.5) for e in entered.values()))
            finally:release.set()
            for role,task in tasks:self.wait_task(task['id'],role=role)

    def test_dependency_rejects_another_parent_and_self_cycle(self):
        self.runner.callback=lambda *_:{'answer':'checkpoint','outcome':{'status':'partial'}}
        from ax_local.api.delegation import A2AError
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4),self.service.turn(self.parent,5):
            one=self.send();self.wait_task(one['id'])
            for ids in ([one['id']],['f'*16]):
                with self.subTest(ids=ids),self.assertRaises(A2AError):
                    self.service.dispatch(self.token,'backend_engineer','SendMessage',{'message':{
                        'messageId':'resume-'+ids[0],'taskId':one['id'],'role':'ROLE_USER','parts':[{'text':'continue'}],
                        'metadata':{'depends_on':ids}}})

    def test_pool_saturation_keeps_a_nested_path_available_and_cancellation_releases_every_lease(self):
        from ax_local.api.worker_queue import WorkerQueue
        from ax_local.tests.test_worker_queue import wait_for
        self.policy['max_depth']=3
        self.policy['max_calls_per_turn']=8
        self.roles['tech_lead']['allowed_roles']=['backend_engineer','qa_engineer']
        for name in ('analyst','observer'):
            self.roles[name]={'agent':'test','instructions':name,'tools':[],'_ax_role':name}
        for role in ('backend_engineer','qa_engineer'):self.roles[role]['allowed_roles']=['analyst']
        self.roles['analyst']['allowed_roles']=['observer']
        self.runner.worker_queue=pool=WorkerQueue(6,.3)
        root=pool.acquire('root');self.addCleanup(pool.release,'root',root)
        original=self.runner.start_chat
        peak=[1];peak_lock=threading.Lock()
        def start(sid,config,**kwargs):
            name='popot-chat-'+sid
            lease=pool.acquire(name,reservation=config['_ax_delegation']['pool_reservation'],**kwargs)
            chat=original(sid,config,**kwargs);chat.container_name=name
            close=chat.close
            def release():close();pool.release(name,lease)
            chat.close=release
            with peak_lock:peak[0]=max(peak[0],pool.status()['active'])
            return chat
        self.runner.start_chat=start
        def callback(chat,task):
            role=chat.config['_ax_role']
            target={'backend_engineer':'analyst','qa_engineer':'analyst','analyst':'observer'}.get(role)
            if target:
                token=self.service.grants[chat.session_id].token
                child=self.send(token=token,role=target,message_id=chat.session_id)
                result=self.wait_task(child['id'],token=token,role=target)
                self.assertEqual(result['metadata']['outcome']['status'],'completed')
            return {'answer':'done','outcome':{'status':'completed'}}
        self.runner.callback=callback
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4),self.service.turn(self.parent,5):
            jobs=[(r,self.send(role=r,message_id=r)) for r in ('backend_engineer','qa_engineer')]
            for role,job in jobs:
                result=self.wait_task(job['id'],role=role)
                self.assertEqual(result['metadata']['outcome']['status'],'completed',result)
        wait_for(lambda:pool.status()['active']==1)
        self.assertLessEqual(peak[0],pool.max_workers)  # Include the full nested path without exceeding the pool.
        self.assertGreaterEqual(peak[0],4)
        self.assertEqual(pool.reservations,{})

    def test_retained_sandbox_preserves_reachable_depth_when_pool_has_capacity(self):
        from ax_local.api.worker_queue import WorkerQueue
        from ax_local.api.delegation import Job,Run
        from popot_agents.orchestrator.main import AgentRunError
        self.policy['max_depth']=5
        pool=WorkerQueue(10,1);pool.reserve('run',8)
        pool.acquire('retained',reservation='run')
        run=Run(time.monotonic()+5,pool=pool,reservation='run',reserved_slots=8)
        def job(i,depth):
            return Job(f'{i:016x}',{'_ax_delegation':{'lineage':['role']*depth}},'',run,run.deadline)
        for i in range(4):run.admitted[str(i)]=job(i,2)
        for depth in (3,4,5,6):
            child=job(depth+10,depth)
            self.assertTrue(self.service._can_start(child))
            run.admitted[child.session_id]=child
        with self.assertRaises(AgentRunError):self.service._can_start(job(20,7))

    def test_terminal_result_is_published_after_previous_attempt_cleanup(self):
        entered,release=threading.Event(),threading.Event();self.addCleanup(release.set)
        original=self.service._cancel_children
        def cleanup(sid):
            if sid!=self.parent:
                entered.set();release.wait(2)
            original(sid)
        self.service._cancel_children=cleanup
        self.runner.callback=lambda *_:{'answer':'checkpoint','outcome':{'status':'partial'}}
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4),self.service.turn(self.parent,5):
            task=self.send()
            self.assertTrue(entered.wait(1))
            try:
                during=self.service.dispatch(self.token,'backend_engineer','GetTask',{'id':task['id']})
                self.assertEqual(during['status']['state'],'TASK_STATE_WORKING')
            finally:release.set()
            self.wait_task(task['id'])

    def test_cancel_during_cleanup_cannot_publish_a_successful_or_resumable_outcome(self):
        entered,release=threading.Event(),threading.Event();self.addCleanup(release.set)
        original=self.service._cancel_children
        def cleanup(sid):
            if sid!=self.parent and not entered.is_set():entered.set();release.wait(2)
            original(sid)
        self.service._cancel_children=cleanup
        self.runner.callback=lambda *_:{'answer':'checkpoint','outcome':{'status':'partial'}}
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4),self.service.turn(self.parent,5):
            task=self.send();self.assertTrue(entered.wait(1))
            job=self.service.jobs[task['id']]
            try:
                result=self.service.dispatch(self.token,'backend_engineer','CancelTask',{'id':task['id']})
                self.assertEqual(result['metadata']['outcome']['status'],'failed')
                self.assertFalse(result['metadata']['resumable'])
            finally:release.set();job.thread.join(2)
            self.assertNotIn(task['id'],self.service.retained)

    def test_cancel_wakes_dependency_and_capacity_waiters_without_leaking_slots(self):
        from ax_local.api.worker_queue import WorkerQueue
        from ax_local.tests.test_worker_queue import wait_for
        self.runner.worker_queue=pool=WorkerQueue(4,.3)
        root=pool.acquire('root');self.addCleanup(pool.release,'root',root)
        release=threading.Event();self.addCleanup(release.set)
        original=self.runner.start_chat
        def start(sid,config,**kwargs):
            name='popot-chat-'+sid
            lease=pool.acquire(name,reservation=config['_ax_delegation']['pool_reservation'],**kwargs)
            chat=original(sid,config,**kwargs);chat.container_name=name
            close=chat.close
            def cancel():close();pool.release(name,lease);release.set()
            chat.close=cancel
            return chat
        self.runner.start_chat=start
        self.runner.callback=lambda *_: (release.wait(2),{'answer':'done','outcome':{'status':'completed'}})[1]
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4),self.service.turn(self.parent,5):
            first=self.send();self.assertTrue(self.runner.entered.wait(1))
            second=self.send(message_id='capacity')
            third=self.service.dispatch(self.token,'backend_engineer','SendMessage',{'message':{
                'messageId':'dependency','role':'ROLE_USER','parts':[{'text':'next'}],
                'metadata':{'depends_on':[first['id']]}}})['task']
            jobs=[self.service.jobs[x['id']] for x in (first,second,third)]
        for job in jobs:
            job.thread.join(2);self.assertFalse(job.thread.is_alive())
            self.assertTrue(job.canceled.is_set())
        wait_for(lambda:pool.status()['active']==1)
        self.assertEqual(pool.reservations,{})

    def test_planner_submits_graph_through_a2a_and_records_real_waits(self):
        import io
        import os
        from unittest.mock import patch
        from ax_local.api.delegation import start_a2a_server
        from ax_local.worker.delegation import make_tools
        from popot_agents.worker.pi_session import run_session

        server = start_a2a_server(self.service, '127.0.0.1', 0)
        self.addCleanup(server.server_close)
        tools = make_tools({'AX_DELEGATION_URL': f'http://127.0.0.1:{server.server_port}',
                            'AX_DELEGATION_TOKEN': self.token, 'AX_DELEGATION_ROLES': '["backend_engineer"]'})
        ready = threading.Barrier(3)
        release = threading.Event()
        self.addCleanup(release.set)
        reports = []

        def callback(chat, task):
            inputs = self.service.turn_context(chat.session_id)['dependency_results']
            if inputs:
                reports.extend(inputs)
            else:
                ready.wait(timeout=5)
                release.wait(timeout=5)
            return {'answer': 'Done', 'outcome': {'status': 'completed', 'evidence': ['verified']}}

        self.runner.callback = callback
        steps = [dict(role='backend_engineer', work_key=key, task='Work on ' + key)
                 for key in ('billing', 'shipping', 'totals')]
        steps[-1]['after'] = ['billing', 'shipping']
        steps[-1]['integration_owner'] = True
        message = call('delegate_plan', {'steps': steps})
        state = {}
        with self.service.workflow(self.parent, time.monotonic()+15, max_turns=4, metadata={'run_id':'a'*32}), \
                self.service.turn(self.parent, 15), \
                patch.dict(os.environ, {'HARNESS_BASE_URL': 'http://fake/v1', 'HARNESS_MODEL': 'test',
                                        'PATH': os.environ['PATH']}, clear=True), \
                patch('popot_agents.worker.model_transport.request.urlopen', return_value=io.BytesIO(
                    json.dumps({'choices': [{'message':message}]}).encode())):
            run_session('Compare billing and shipping', {'_ax_role': 'planner', 'tools': []}, state=state,
                     extra_tools=tools, run_context=self.service.turn_context(self.parent))
            ready.wait(timeout=5)
            self.assertEqual(len(self.runner.chats), 2)
            ids = state['await_tasks']['session_ids']
            self.assertEqual(len(ids), 3)
            self.assertEqual(self.service.turn_context(self.parent)['publication_owner'], ids[-1])
            release.set()
            self.wait_task(ids[-1])
            self.assertEqual({r['sessionId'] for r in reports}, set(ids[:2]))
        metrics = self.service.graph.snapshot()['resourceMetrics'][0]['scopeMetrics'][0]['metrics']
        groups = {m['name']: m['gauge']['dataPoints'] for m in metrics}
        self.assertEqual(len(groups['popot_agent_edge']), 5)
        self.assertIn('dependencies', str(groups['popot_agent_wait_seconds']))

    def test_native_a2a_sdk_passes_dependencies_and_delivers_their_reports(self):
        from ax_local.worker.delegation import make_tools
        from ax_local.api.delegation import start_a2a_server
        reports=[]
        def callback(chat,task):
            context=self.service.turn_context(chat.session_id)
            reports.extend(context['dependency_results'])
            return {'answer':task,'outcome':{'status':'completed','evidence':['verified'],
                'errors':[],'remaining_work':[]}}
        self.runner.callback=callback
        server=start_a2a_server(self.service,'127.0.0.1',0)
        self.addCleanup(server.server_close)
        tool=make_tools({'AX_DELEGATION_URL':f'http://127.0.0.1:{server.server_port}',
            'AX_DELEGATION_TOKEN':self.token,'AX_DELEGATION_ROLES':'["backend_engineer"]'})['delegate_task']['call']
        with self.service.workflow(self.parent,time.monotonic()+5,max_turns=4),self.service.turn(self.parent,5):
            first=json.loads(tool({'role':'backend_engineer','task':'prepare'},timeout_seconds=3,call_id='prepare'))
            second=json.loads(tool({'role':'backend_engineer','task':'integrate','depends_on':[first['sessionId']]},
                timeout_seconds=3,call_id='integrate'))
            self.wait_task(second['sessionId'])
        self.assertEqual(reports[0]['sessionId'],first['sessionId'])
        self.assertEqual(reports[0]['answer'],'prepare')


class PublicationOwnershipTests(unittest.TestCase):
    def test_reviewer_cannot_create_local_commit(self):
        from popot_agents.worker.delegation_policy import check_publication_owner
        from popot_agents.tools import ToolInputError
        context={'session_id':'a'*16,'publication_owner':None,'role':'code_reviewer'}
        with self.assertRaisesRegex(ToolInputError, 'reviewer'):
            check_publication_owner('bash',{'command':'git -C repo commit -m fix'},context)

    def test_reviewer_can_inspect_history_but_not_commit(self):
        from popot_agents.worker.delegation_policy import check_publication_owner
        context={'session_id':'a'*16,'publication_owner':None,'role':'code_reviewer'}
        check_publication_owner('bash',{'command':'git log --grep=commit'},context)

    def test_reviewer_commit_guard_sees_past_git_global_options(self):
        from popot_agents.worker.delegation_policy import check_publication_owner
        from popot_agents.tools import ToolInputError
        context={'session_id':'a'*16,'publication_owner':None,'role':'code_reviewer'}
        for command in ('git --no-pager commit -m x','git -c a=b --no-pager commit -m x',
                        'git --work-tree=/w commit -m x'):
            with self.subTest(command=command),self.assertRaisesRegex(ToolInputError, 'reviewer'):
                check_publication_owner('bash',{'command':command},context)

    def test_reviewer_cannot_create_commit_objects(self):
        from popot_agents.worker.delegation_policy import check_publication_owner
        from popot_agents.tools import ToolInputError
        context={'session_id':'a'*16,'publication_owner':None,'role':'code_reviewer'}
        with self.assertRaisesRegex(ToolInputError, 'reviewer'):
            check_publication_owner('bash',{'command':'git commit-tree -m x'},context)

    def test_reviewer_guard_ignores_a_missing_command(self):
        from popot_agents.worker.delegation_policy import check_publication_owner
        context={'session_id':'a'*16,'publication_owner':None,'role':'code_reviewer'}
        check_publication_owner('bash',{'command':None},context)

    def test_non_owner_cannot_publish_branch_but_can_prepare_and_test(self):
        from popot_agents.worker.delegation_policy import check_publication_owner
        from popot_agents.tools import ToolInputError
        context={'session_id':'a'*16,'publication_owner':'b'*16}
        for name,args in [('bash',{'command':'git push origin feature'}),
                ('mcp__github__push_files',{}),('mcp__github__merge_pull_request',{})]:
            with self.subTest(name=name),self.assertRaises(ToolInputError):
                check_publication_owner(name,args,context)
        check_publication_owner('bash',{'command':'git commit -m fix && python3 -m unittest'},context)
        check_publication_owner('bash',{'command':'git log --grep=push'},context)
        check_publication_owner('mcp__github__pull_request_review_write',{},context)
        check_publication_owner('bash',{'command':'git push origin feature'},
            {'session_id':'b'*16,'publication_owner':'b'*16})


class PublicationCommandParsingTests(unittest.TestCase):
    def test_unbalanced_quotes_do_not_describe_an_executable_command(self):
        from popot_agents.work_evidence import executed_commands
        self.assertEqual(list(executed_commands('git commit -m "unclosed')), [])

    def test_option_scan_handles_missing_values_and_non_git_segments(self):
        from popot_agents.worker.delegation_policy import check_publication_owner
        context={'session_id':'a'*16,'publication_owner':None,'role':'code_reviewer'}
        for command in ('git', 'git -C', 'git --no-pager', 'echo hi && git log'):
            with self.subTest(command=command):
                self.assertIsNone(check_publication_owner('bash', {'command':command}, context))


class PlannerPlanTests(unittest.TestCase):
    def run_plan(self, steps, delegate, *more, role='planner'):
        return reliability.AgentReliabilityTests().run_sequence(
            [call('delegate_plan', {'steps': steps}, 'plan'), *more], delegate=delegate,
            role={'tools': ['calculate'], '_ax_role': role},
            run_context={'run_id': 'example', 'authorization': ['Compare the reports']})

    def test_graph_dispatches_ready_work_and_binds_real_children_before_waiting(self):
        delegate = Mock(side_effect=[pending(c * 16) for c in 'abc'])
        steps = [{'work_key': 'summary', 'task': 'Compare', 'after': ['north', 'south']},
                 {'work_key': 'south', 'task': 'Verify last year'},
                 {'work_key': 'north', 'task': 'Check this year'}]
        _, state, bodies = self.run_plan([dict(step, role='qa_engineer') for step in steps], delegate)
        self.assertIn('delegate_plan', [t['function']['name'] for t in bodies[0]['tools']])
        self.assertEqual(len(bodies), 1)
        self.assertEqual(delegate.call_count, 3)
        first, second, last = [c.args[0] for c in delegate.call_args_list]
        self.assertNotIn('depends_on', first)
        self.assertNotIn('depends_on', second)
        self.assertIn('Compare', last['task'])
        self.assertEqual(set(last['depends_on']), {'a' * 16, 'b' * 16})
        self.assertEqual(set(state['await_tasks']['session_ids']), {c * 16 for c in 'abc'})

    def test_bad_graph_never_submits_a_partial_plan(self):
        helper = reliability.AgentReliabilityTests()
        step = {'role': 'qa_engineer', 'task': 'Check', 'work_key': 'one'}
        for second in (step, dict(step, work_key='two', role='forbidden'),
                       dict(step, work_key='two', stage='consultation'),
                       dict(step, work_key='two', wait_for='none'),
                       dict(step, work_key='two', after=['missing']),
                       dict(step, work_key='two', after=['two'])):
            with self.subTest(second=second):
                delegate = Mock()
                _, _, bodies = self.run_plan([step, second], delegate,
                    helper.result('blocked', remaining=['Correct the plan']))
                delegate.assert_not_called()
                self.assertIn('delegate_plan', [t['function']['name'] for t in bodies[0]['tools']])

    def test_missing_session_skips_only_its_dependents(self):
        delegate = Mock(side_effect=[json.dumps({'isError': True, 'error': 'unavailable'}), pending()])
        steps = [{'role': 'qa_engineer', 'task': k, 'work_key': k} for k in ['a', 'b', 'c']]
        steps[2]['after'] = ['a']
        _, state, _ = self.run_plan(steps, delegate)
        self.assertEqual(delegate.call_count, 2)
        self.assertEqual(state['await_tasks']['session_ids'], ['a' * 16])
        self.assertTrue(any('prerequisite' in m.get('content', '') for m in state['messages'] if m['role']=='tool'))

    def test_only_durable_planners_with_budget_get_a_plan(self):
        helper = reliability.AgentReliabilityTests()
        for role, context in [('analyst', {'run_id': 'example'}), ('planner', {}),
                              ('planner', {'run_id': 'example', 'delegations_remaining': 1}),
                              ('planner', {'run_id': 'example', 'can_delegate': False})]:
            with self.subTest(role=role, context=context):
                _, _, bodies = helper.run_sequence([helper.result()], delegate=Mock(),
                    role={'tools': ['calculate'], '_ax_role': role}, run_context=context)
                self.assertNotIn('delegate_plan', [t['function']['name'] for t in bodies[0]['tools']])

    def test_plan_limits_review_and_qa_to_verification_owner(self):
        helper = reliability.AgentReliabilityTests()
        roles = ['backend_engineer', 'qa_engineer', 'code_reviewer']
        for owner, expected in [('planner', roles), ('other', ['backend_engineer'])]:
            with self.subTest(owner=owner):
                _, _, bodies = helper.run_sequence([helper.result()], delegate=Mock(), delegation_roles=roles,
                    role={'tools': ['calculate'], '_ax_role': 'planner'},
                    run_context={'run_id': 'example', 'session_id': 'planner', 'verification_owner': owner})
                plan = next(t['function'] for t in bodies[0]['tools'] if t['function']['name'] == 'delegate_plan')
                step = plan['parameters']['properties']['steps']['items']
                self.assertCountEqual(step['properties']['role']['enum'], expected)
                task = next(t['function'] for t in bodies[0]['tools'] if t['function']['name'] == 'delegate_task')
                for schema in (task['parameters'], step):
                    self.assertEqual('integration_owner' in schema['properties'], owner == 'planner')

    def test_non_owner_cannot_delegate_integration_even_in_a_later_plan_step(self):
        helper = reliability.AgentReliabilityTests()
        owner = {'role': 'backend_engineer', 'task': 'Integrate', 'work_key': 'result', 'integration_owner': True}
        other = {'role': 'backend_engineer', 'task': 'Prepare input', 'work_key': 'input'}
        for request in (call('delegate_task', owner), call('delegate_plan', {'steps': [other, owner]})):
            delegate = Mock()
            _, _, bodies = helper.run_sequence([request, helper.result('partial')], delegate=delegate,
                delegation_roles=['backend_engineer'], role={'tools': [], '_ax_role': 'planner'},
                run_context={'run_id': 'example', 'session_id': 'planner', 'verification_owner': 'other'})
            delegate.assert_not_called()
            self.assertTrue(any('Only the verification owner' in m['content'] for m in bodies[-1]['messages']
                                if m['role'] == 'tool'))

    def test_running_child_is_selectable_as_dependency(self):
        helper = reliability.AgentReliabilityTests()
        _, _, bodies = helper.run_sequence([helper.delegate_call(),
            call('await_tasks', {'session_ids': ['a' * 16]})], delegate=Mock(return_value=pending()))
        schema = next(t['function'] for t in bodies[1]['tools'] if t['function']['name'] == 'delegate_task')
        self.assertEqual(schema['parameters']['properties']['depends_on']['items']['enum'], ['a' * 16])


def test_planner_can_watch_ci_alongside_disjoint_repairs_and_join_only_the_fixes():
    helper = reliability.AgentReliabilityTests()
    target = {'repository': 'team/repo', 'pullRequest': 74, 'coverage_scope': 'patch',
              'minimum_coverage': 100, 'issues': True, 'repair': True}
    steps = [dict(role='backend_engineer', work_key=key, task=task, revision='a' * 40)
             for key, task in [('check', 'Watch CI'), ('parser', 'Cover parser cases'),
                               ('writer', 'Fix writer issue'), ('join', 'Integrate patches')]]
    steps[0]['stage'] = 'pr_readiness'
    steps[-1].update(after=['parser', 'writer'], integration_owner=True)
    delegate = Mock(side_effect=[pending(c * 16).replace('qa_engineer', 'backend_engineer') for c in 'abcd'])
    actions = [call('delegate_plan', {'steps': steps, 'wait_for': 'any'}), helper.result()]
    _, state, bodies = helper.run_sequence(actions, role={'_ax_role': 'planner', 'tools': []},
                                           delegate=delegate, delegation_roles=('backend_engineer',),
                                           run_context={'run_id': 'run', 'pr_requirements': target})
    plan = next(t['function'] for t in bodies[0]['tools'] if t['function']['name'] == 'delegate_plan')
    assert 'pr_readiness' in plan['parameters']['properties']['steps']['items']['properties']['stage']['enum']
    direct = next(t['function'] for t in bodies[0]['tools'] if t['function']['name'] == 'delegate_task')
    description = direct['parameters']['properties']['stage']['description']
    assert plan['parameters']['properties']['steps']['items']['properties']['stage']['description'] == description
    assert 'subtask' in description
    assert 'independent' in description
    assert 'no shell' in description
    first, parser, writer, join = [c.args[0] for c in delegate.call_args_list]
    assert first['_pr_assessment']
    assert first['_scope_revision'] == 'a' * 40
    assert 'depends_on' not in parser
    assert 'depends_on' not in writer
    assert join['depends_on'] == ['b' * 16, 'c' * 16]
    assert join['integration_owner']
    assert state['await_tasks']['wait_for'] == 'any'
    assert set(state['await_tasks']['session_ids']) == {c * 16 for c in 'abcd'}


def test_planner_selects_early_results_or_continues_own_work():
    helper = reliability.AgentReliabilityTests()
    steps = [{'role': 'qa_engineer', 'task': key, 'work_key': key} for key in ('billing', 'shipping')]
    for mode in ('any', 'none'):
        delegate = Mock(side_effect=[pending(c * 16) for c in 'ab'])
        actions = [call('delegate_plan', {'steps': steps, 'wait_for': mode})]
        if mode == 'none':
            actions += [call('calculate', {'expression': '2+2'}, 'own'),
                        call('await_tasks', {'session_ids': ['b' * 16]}, 'late')]
        _, state, _ = helper.run_sequence(actions, delegate=delegate, role={'_ax_role': 'planner', 'tools': ['calculate']},
                                           run_context={'run_id': 'example', 'authorization': ['Compare']})
        assert delegate.call_count == 2
        if mode == 'any':
            assert state['await_tasks']['wait_for'] == 'any'
            assert set(state['await_tasks']['session_ids']) == {'a' * 16, 'b' * 16}
        else:
            assert state['await_tasks']['session_ids'] == ['b' * 16]
            assert any(m.get('tool_call_id') == 'own' and '4' in m['content'] for m in state['messages'])


def test_plan_wait_any_delivers_an_already_finished_step_before_waiting_for_others():
    helper = reliability.AgentReliabilityTests()
    steps = [dict(role='qa_engineer', work_key=key, task='Check ' + key) for key in ('one', 'two')]
    completed = json.dumps({'sessionId': 'c' * 16, 'role': 'qa_engineer', 'state': 'TASK_STATE_COMPLETED',
                            'answer': 'Ready', 'outcome': {'status': 'completed', 'evidence': ['Checked']}})
    delegate = Mock(side_effect=[pending(), completed])
    actions = [call('delegate_plan', {'steps': steps, 'wait_for': 'any'}),
               call('await_tasks', {'session_ids': ['a' * 16]}, 'late')]
    _, state, bodies = helper.run_sequence(actions, role={'_ax_role': 'planner', 'tools': []}, delegate=delegate,
                                           run_context={'run_id': 'example', 'authorization': ['Compare']})
    assert len(bodies) == 2
    assert 'Ready' in str(bodies[1]['messages'])
    assert state['await_tasks'] == {'session_ids': ['a' * 16], 'wait_for': 'all'}


def test_invalid_wait_mode_and_qa_consultation_start_no_workers():
    helper = reliability.AgentReliabilityTests()
    delegate = Mock()
    steps = [dict(role='qa_engineer', work_key=key, task='Check ' + key) for key in ('one', 'two')]
    actions = [call('delegate_plan', {'steps': steps, 'wait_for': 'later'}, 'plan'),
               call('delegate_task', dict(steps[0], stage='consultation'), 'advice'),
               helper.result('blocked', remaining=['Correct the plan'])]
    _, _, bodies = helper.run_sequence(actions, role={'_ax_role': 'planner', 'tools': []}, delegate=delegate,
                                       run_context={'run_id': 'example', 'authorization': ['Check both']})
    delegate.assert_not_called()
    messages = str(bodies[-1]['messages'])
    assert 'wait_for must be all, any or none' in messages
    assert 'Consultation requires an implementation specialist' in messages


def test_read_only_advice_does_not_replace_an_implementation_assignment():
    helper = reliability.AgentReliabilityTests()
    for identity in ({}, {'work_key': 'billing'}):
        delegate = Mock(side_effect=[json.dumps({**json.loads(pending(c * 16)), 'role': 'backend_engineer'})
                                     for c in 'ab'])
        task = {'role': 'backend_engineer', 'task': 'Resolve the billing issue', **identity}
        actions = [call('delegate_task', dict(task, stage=stage), stage) for stage in ('consultation', 'subtask')]
        actions.append(call('await_tasks', {'session_ids': ['a' * 16]}, 'join'))
        _, state, _ = helper.run_sequence(actions, delegate=delegate, delegation_roles=('backend_engineer',),
                                         run_context={'run_id': 'example', 'authorization': [task['task']]})
        assert len(state['failed_delegations']) == 2


def test_specialist_receives_read_only_scope_even_when_the_root_requests_changes():
    helper = reliability.AgentReliabilityTests()
    _, state, bodies = helper.run_sequence([helper.result()], role={'_ax_role': 'backend_engineer', 'tools': []},
        run_context={'run_id': 'example', 'authorization': ['Fix https://github.com/team/repo/pull/42'],
                     'stage': 'consultation', 'assignments': ['Explain the problem']})
    assert state['outcome']['status'] == 'completed'
    assert any('"stage": "consultation"' in m['content'] and 'read-only advice' in m['content']
               for m in bodies[0]['messages'] if m['role'] == 'system')


def test_worker_observations_determine_if_an_engineering_assignment_requires_verification(tmp_path, monkeypatch):
    helper = reliability.AgentReliabilityTests()
    monkeypatch.setattr('popot_agents.tools.WORKSPACE_ROOT', tmp_path)
    (tmp_path / 'guide.md').write_text('deployment steps')
    task = 'Inspect the deployment guide'
    context = {'run_id': 'example', 'authorization': [task]}
    role = {'_ax_role': 'backend_engineer', 'tools': ['read_file', 'write_file']}
    for edit in (False, True):
        action = (call('write_file', {'path': 'guide.md', 'content': 'edited'}) if edit
                  else call('read_file', {'path': 'guide.md'}))
        _, saved, _ = helper.run_sequence([action, helper.result('partial', remaining=['Check the result'])],
                                          role=role, run_context=context)
        _, child, bodies = helper.run_sequence([call('read_file', {'path': 'guide.md'}, 'verify'), helper.result()],
                                               state=saved, role=role, run_context=context)
        expected = 'edited' if edit else 'deployment steps'
        assert any(m.get('tool_call_id') == 'verify' and expected in m['content'] for m in bodies[-1]['messages'])
        reply = {'sessionId': 'c' * 16, 'role': 'backend_engineer', 'state': 'TASK_STATE_COMPLETED',
                 'answer': 'Documented procedure', 'outcome': child['outcome']}
        _, parent, _ = helper.run_sequence([call('delegate_task', {'role': 'backend_engineer', 'task': task}),
                                             helper.result()],
            role={'_ax_role': 'planner', '_workflow_coordinator': True, 'tools': []}, run_context=context,
            delegate=Mock(return_value=json.dumps(reply)), delegation_roles=('backend_engineer',))
        if edit:
            assert parent['outcome']['reason'] == 'workflow_validation_missing'
        else:
            assert parent['outcome']['status'] == 'completed'


def test_read_only_specialist_advice_needs_no_implementation_qa():
    helper = reliability.AgentReliabilityTests()
    task = 'Explain the deployment procedure'
    args = {'role': 'backend_engineer', 'task': task, 'stage': 'consultation'}
    reply = {'sessionId': 'c' * 16, 'role': 'backend_engineer', 'stage': 'consultation',
             'state': 'TASK_STATE_COMPLETED', 'answer': 'Documented procedure',
             'outcome': {'status': 'completed', 'evidence': ['Read the deployment guide']}}
    delegate = Mock(return_value=json.dumps(reply))
    _, state, _ = helper.run_sequence([call('delegate_task', args), helper.result()],
        role={'_ax_role': 'planner', '_workflow_coordinator': True, 'tools': []},
        run_context={'run_id': 'example', 'authorization': [task]},
        delegate=delegate, delegation_roles=('backend_engineer',))
    assert state['outcome']['status'] == 'completed'
    assert delegate.call_args.args[0]['stage'] == 'consultation'
    del reply['stage']
    _, unscoped, _ = helper.run_sequence([call('delegate_task', args), helper.result()],
        role={'_ax_role': 'planner', '_workflow_coordinator': True, 'tools': []},
        run_context={'run_id': 'example', 'authorization': [task]},
        delegate=Mock(return_value=json.dumps(reply)), delegation_roles=('backend_engineer',))
    assert unscoped['outcome']['reason'] == 'workflow_validation_missing'
