"""Expose allowed AX roles as a bounded A2A delegation tool to the model."""

import asyncio
from functools import partial
import hashlib
import json
import os
import re
import time
from urllib.parse import urlsplit

import httpx
from google.protobuf.json_format import MessageToDict, ParseError
from a2a.client.client import ClientCallContext
from a2a.client.errors import A2AClientError
from a2a.client.transports.jsonrpc import JsonRpcTransport
from a2a.types import a2a_pb2 as types
from a2a.utils.errors import A2AError as SDKError
from a2a.utils.proto_utils import validate_proto_required_fields

from popot_agents.prompts import render_prompt
from popot_agents.runtime_config import RUNTIME
from popot_agents.progress import forward_progress, is_progress_message, format_progress
from popot_agents.tools import ToolInputError
from popot_agents import tools as native_tools

SESSION_ID_PATTERN = r"^[0-9a-f]{16}$"


def _can_handoff_repository(config, recipients, probe):
    return (probe is None and 'bash' in config.get('tools', [])
            and config.get('permissions', {}).get('shell') is True
            and config['permissions'].get('workspace') != 'temporary'
            and any(role in {'code_reviewer', 'qa_engineer'} for role in recipients))


def make_tools(environ: dict | None = None, *, probe: dict | None = None) -> dict:
    environ = os.environ if environ is None else environ
    url, token = environ.get("AX_DELEGATION_URL"), environ.get("AX_DELEGATION_TOKEN")
    allowed = json.loads(environ.get("AX_DELEGATION_ROLES", "[]"))
    if not url or not token or not allowed:
        return {}
    descriptions = json.loads(environ.get("AX_DELEGATION_DESCRIPTIONS", "{}"))
    capabilities = json.loads(environ.get('AX_DELEGATION_CAPABILITIES', '{}'))
    catalog = "\n".join(f"- {role}: {descriptions.get(role, 'Specialist role: ' + role)}" +
                        ('\n  Configured capabilities belong to the selected child role; '
                         'they do not grant you these tools (not a verified access check): ' +
                         json.dumps(capabilities[role], ensure_ascii=False) if role in capabilities else '')
                        for role in allowed)
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname \
            or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("invalid AX delegation endpoint")
    schema = {"type": "function", "function": {
        "name": "delegate_task",
        "description": render_prompt('delegation/tool') + '\n' + catalog,
        "parameters": {"type": "object", "properties": {
            "role": {"type": "string", "enum": allowed},
            "task": {"type": "string", "description": "Task or corrective instructions with requirements and relevant input data"},
            "repository_path": {"type": "string", "description":
                "Local committed repository to transfer natively to code_reviewer or qa_engineer. "
                "Runtime transfers verified bundle bytes and pins HEAD; no base64 in task text. Requires bash/shell permission."},
            "session_id": {"type": "string", "pattern": SESSION_ID_PATTERN, "minLength": 16, "maxLength": 16,
                           "description": "Continue unfinished work using that child's exact returned sessionId. "
                                          "await_tasks and depends_on do not resume it. "
                                          "Omit this property entirely for a new task; never use None, null or an empty string."},
            "depends_on": {"type":"array","items":{"type":"string","pattern":SESSION_ID_PATTERN},
                "uniqueItems":True,"maxItems":16,
                "description":"Successful direct child sessionIds required before a new task starts. "
                              "This does not resume a child; use session_id to continue unfinished work. Omit for independent work."},
            "replaces_session_id": {"type": "string", "pattern": SESSION_ID_PATTERN,
                "description": "Failed non-resumable child being replaced for the same subtask. "
                               "Runtime carries its prior result and resolves that failure on success. "
                               "Combine with session_id only to reuse a retained completed replacement. "
                               "Resumable children must be continued."}},
            "required": ["role", "task"], "additionalProperties": False}}}
    config = json.loads(environ.get('HARNESS_ROLE_JSON', '{}'))
    if not _can_handoff_repository(config, allowed, probe):
        schema['function']['parameters']['properties'].pop('repository_path')
        schema['function']['description'] += (
            '\nRepository transfer is unavailable to this caller. Delegate using role and task; '
            'include the repository URL/ref in task. The child has its own workspace; '
            'do not pass the parent workspace path.')
    poll_interval = float(environ.get("AX_DELEGATION_POLL_SECONDS", "0.5"))

    tools = {"delegate_task": {"schema": schema, "call": partial(
        delegate, url=url, token=token, allowed=allowed, poll_interval=poll_interval, probe=probe)}}
    if probe is None:
        tools['await_tasks'] = {'schema':{'type':'function','function':{
            'name':'await_tasks','description':'Yield only when child results are needed. The server waits outside the model turn, then resumes with results. Continue independent work before calling this. This does not resume a completed or blocked child; use delegate_task with its session_id and corrective task.',
            'parameters':{'type':'object','properties':{
                'session_ids':{'type':'array','minItems':1,'maxItems':16,'uniqueItems':True,
                    'items':{'type':'string','pattern':'^[0-9a-f]{16}$'}},
                'wait_for':{'type':'string','enum':['all','any'],'default':'all'}},
                'required':['session_ids'],'additionalProperties':False}}},'call':await_tasks}
    return tools


def await_tasks(arguments, **_options):
    if not isinstance(arguments,dict) or set(arguments)-{'session_ids','wait_for'}:
        raise ToolInputError('await_tasks requires session_ids and optional wait_for=all|any')
    ids=arguments.get('session_ids')
    if not isinstance(ids,list) or not 1 <= len(ids) <= 16 or any(
            not isinstance(s,str) or not re.fullmatch(r'[a-f0-9]{16}',s) for s in ids) or len(set(ids))!=len(ids) \
            or arguments.get('wait_for','all') not in {'all','any'}:
        raise ToolInputError('await_tasks requires unique child session_ids and wait_for=all|any')
    return json.dumps({'await_tasks':{'session_ids':ids,'wait_for':arguments.get('wait_for','all')}})


def _validate_child_session(arguments, probe):
    if 'session_id' in arguments and (probe is not None or not isinstance(arguments['session_id'], str)
            or not re.fullmatch(r'[0-9a-f]{16}', arguments['session_id'])):
        raise ToolInputError('session_id must be a returned child sessionId (16 lowercase hexadecimal characters). '
                             'Omit session_id entirely for a new task; never use placeholders.')


def delegate(arguments, *, timeout_seconds, call_id, url, token, allowed, poll_interval, probe):
    started = time.monotonic()
    arguments = dict(arguments) if isinstance(arguments, dict) else arguments
    scope_assignment = arguments.pop('_scope_assignment', None) if isinstance(arguments, dict) else None
    assessment = arguments.pop('_pr_assessment', False) if isinstance(arguments, dict) else False
    consultation = isinstance(arguments, dict) and arguments.get('stage') == 'consultation'
    if consultation:
        arguments.pop('stage')
    revision = arguments.pop('_scope_revision', None) if isinstance(arguments, dict) else None
    if not isinstance(arguments, dict) or not {'role', 'task'} <= set(arguments) \
            or set(arguments) - {'role', 'task', 'session_id', 'depends_on', 'repository_path', 'integration_owner'} \
            or arguments["role"] not in allowed or not isinstance(arguments["task"], str) \
            or not arguments["task"].strip() \
            or len(arguments["task"]) > RUNTIME["limits"]["message_chars"]:
        return json.dumps({"isError": True,
                           "error": "delegate_task requires an allowed role and a nonempty task"})
    _validate_child_session(arguments, probe)
    bundle = None
    if 'repository_path' in arguments:
        config = json.loads(os.getenv('HARNESS_ROLE_JSON', '{}'))
        if not _can_handoff_repository(config, [arguments['role']], probe):
            raise ToolInputError('Repository handoff requires a shell-authorized sender and a reviewer/QA recipient. '
                                 'Omit repository_path and include the repository URL/ref in task; '
                                 'the child works in its own workspace.')
        bundle = json.loads(native_tools._file_action('export_repository',
            {'path': arguments.pop('repository_path'), 'revision': revision}, timeout_seconds))
        revision = bundle['revision']
    remaining = timeout_seconds - (time.monotonic() - started)
    if remaining <= 0:
        raise TimeoutError('Repository handoff exhausted delegation budget; no child submitted')
    invocation = DelegationRequest(arguments, url, token, poll_interval, probe, remaining, call_id)
    invocation.scope_assignment, invocation.revision = scope_assignment, revision
    stage = 'consultation' if consultation else None
    invocation.stage = 'pr_readiness' if assessment else stage
    invocation.repository_bundle = bundle
    return asyncio.run(invocation.execute())


def delegated_result(task, role, probe):
    result = {"sessionId": task.id, "role": role, "state": types.TaskState.Name(task.status.state)}
    metadata = MessageToDict(task).get('metadata', {})
    if metadata.get('stage') in ('pr_readiness', 'consultation'):
        result['stage'] = metadata['stage']
    if isinstance(metadata.get('observations'), list):
        result['observations'] = metadata['observations']
    if isinstance(metadata.get('reportedAt'), str):
        result['reportedAt'] = metadata['reportedAt']
    if metadata.get('durable') is True and task.status.state in {types.TASK_STATE_SUBMITTED, types.TASK_STATE_WORKING}:
        return {**result, 'pending':True, 'resumable':False,
                'outcome':{'status':'partial','reason':'child_running','evidence':[],
                           'errors':[],'remaining_work':['Await the durable child result']}}
    outcome = metadata.get('outcome')
    result['outcome'] = outcome if isinstance(outcome, dict) else {
        'status': 'failed', 'reason': 'missing_or_invalid_outcome'}
    result['resumable'] = metadata.get('resumable') is True
    if metadata.get('continuation_skipped') is True:
        result.update(continuation_skipped=True, notice='This session already completed. '
                      'This is its saved result; no new work was executed.')
    if probe is not None:
        result['activity'] = MessageToDict(task).get('metadata', {}).get('activity', [])
    if task.status.state == types.TASK_STATE_COMPLETED:
        answer = "\n".join(part.text for artifact in task.artifacts
                           for part in artifact.parts if part.HasField("text"))
        limit = RUNTIME["limits"]["tool_output_chars"]
        result.update(answer=answer[:limit], truncated=len(answer) > limit)
        if result['outcome'].get('status') != 'completed':
            result.update(isError=True, error='delegated task is incomplete; inspect evidence and '
                          'remaining work. Resume the same session only for required work '
                          'when enough time remains; otherwise report partial.')
        if not answer.strip() or result['truncated']:
            result.update(isError=True, error='delegated answer is empty or truncated; '
                          'inspect the child session before repeating external actions')
    else:
        reason = "\n".join(part.text for part in task.status.message.parts if part.HasField("text"))
        result["error"] = reason[:500] or "delegated task did not complete successfully"
        result['isError'] = True
        failure = MessageToDict(task).get("metadata", {}).get("failure")
        if isinstance(failure, dict):
            result["failure"] = {key: value[:100] for key, value in failure.items()
                                 if key in {"stage", "code", "error_type"} and isinstance(value, str)}
    return result


class DelegationRequest:
    """State and deadline for one call; concurrent tool calls never share it."""

    def __init__(self, arguments, url, token, poll_interval, probe, timeout_seconds, call_id):
        self.arguments, self.token, self.probe = arguments, token, probe
        self.poll_interval, self.call_id = poll_interval, call_id
        self.deadline = time.monotonic() + timeout_seconds
        self.endpoint = url.rstrip("/") + "/a2a/" + arguments["role"]
        self.task_id = None
        self.progress_seq = 0
        self.scope_assignment = self.revision = None
        self.stage = None
        self.repository_bundle = None

    def forward_task_progress(self, task):
        activity = MessageToDict(task).get('metadata', {}).get('activity', [])
        if not isinstance(activity, list):
            return
        for item in activity[:64]:
            if not isinstance(item, dict):
                continue
            seq, message = item.get('seq'), item.get('message')
            if isinstance(seq, (int, float)) and self.progress_seq < seq <= 2**53 \
                    and seq == int(seq) and is_progress_message(message):
                self.progress_seq = int(seq)
                forward_progress(message)

    async def invoke(self, operation, *, cleanup=False):
        remaining = 2 if cleanup else self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("delegation deadline exceeded")
        context = ClientCallContext(timeout=min(5, remaining))
        response = await asyncio.wait_for(operation(context), timeout=min(5, remaining))
        validate_proto_required_fields(response)
        return response

    async def send(self, transport):
        params = types.SendMessageRequest(
            message=types.Message(message_id=hashlib.sha256(self.call_id.encode()).hexdigest(),
                                  role=types.ROLE_USER,
                                  parts=[types.Part(text=self.arguments["task"])]),
            configuration=types.SendMessageConfiguration(return_immediately=True))
        if self.scope_assignment is not None:
            params.message.metadata.update({'scope_assignment':self.scope_assignment})
        if self.stage:
            params.message.metadata.update({'stage': self.stage})
        if self.revision is not None:
            params.message.metadata.update({'revision':self.revision})
        if self.repository_bundle is not None:
            params.message.metadata.update({'repository_bundle': self.repository_bundle})
        if 'integration_owner' in self.arguments:
            params.message.metadata.update({'integration_owner': self.arguments['integration_owner']})
        if 'depends_on' in self.arguments:
            params.message.metadata.update({'depends_on':self.arguments['depends_on']})
        if self.probe is not None:
            params.message.metadata.update({'harness2': self.probe})
        if self.arguments.get('session_id'):
            params.message.task_id = self.arguments['session_id']

        async def send(context):
            params.message.metadata.update({'timeout_seconds': self.deadline - time.monotonic()})
            return await transport.send_message(params, context=context)

        attempt = 0
        while True:
            try:
                return await self.invoke(send)
            except (A2AClientError, asyncio.TimeoutError) as exc:
                # The server deduplicates this message ID, including acceptance
                # whose response was lost. Never ask the model to resubmit it.
                if not isinstance(exc, asyncio.TimeoutError) and not isinstance(exc.__cause__, httpx.RequestError):
                    raise
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise
                attempt += 1
                forward_progress(format_progress('delegation_reconnecting', attempt=attempt,
                                                 target_role=self.arguments['role']))
                await asyncio.sleep(min(2, .5 * attempt, remaining))

    async def poll(self, task, transport):
        self.task_id = task.id
        self.forward_task_progress(task)
        while task.status.state in {types.TASK_STATE_SUBMITTED, types.TASK_STATE_WORKING}:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("delegation deadline exceeded")
            await asyncio.sleep(min(self.poll_interval, remaining))
            task = await self.invoke(lambda ctx: transport.get_task(
                types.GetTaskRequest(id=self.task_id), context=ctx))
            self.forward_task_progress(task)
        return task

    async def cancel(self, transport):
        if self.task_id:
            try:
                await self.invoke(lambda ctx: transport.cancel_task(
                    types.CancelTaskRequest(id=self.task_id), context=ctx), cleanup=True)
            except (ValueError, OSError, asyncio.TimeoutError, ParseError, SDKError):
                pass

    async def execute(self):
        headers = {"A2A-Version": "1.0", "Authorization": "Bearer " + self.token,
                   "Accept-Encoding": "identity"}
        async with httpx.AsyncClient(headers=headers, trust_env=False,
                                     transport=BoundedHTTPTransport()) as client:
            transport = JsonRpcTransport(client, types.AgentCard(), self.endpoint)
            try:
                response = await self.send(transport)
                if not response.HasField("task"):
                    raise ValueError("delegation did not return a task")
                if MessageToDict(response.task).get('metadata', {}).get('durable') is True and self.probe is None:
                    return json.dumps(delegated_result(response.task, self.arguments['role'], None), ensure_ascii=False)
                task = await self.poll(response.task, transport)
                return json.dumps(delegated_result(task, self.arguments["role"], self.probe), ensure_ascii=False)
            except (ValueError, KeyError, TypeError, OSError, asyncio.TimeoutError, ParseError, SDKError) as exc:
                await self.cancel(transport)
                issue = (str(exc)[:300] if type(exc) is ValueError or
                         isinstance(exc, SDKError) and not isinstance(exc, A2AClientError)
                         else "delegation failed or exceeded the turn deadline")
                return json.dumps({"sessionId": self.task_id or self.arguments.get('session_id'), "role": self.arguments["role"],
                                   "isError": True, "error": issue})


def run_probe(task: str, prompt: str, *, timeout_seconds: float, call_id: str,
              environ: dict | None = None) -> dict:
    """Runtime-only call; this capability is never exposed as a model tool."""
    environ = os.environ if environ is None else environ
    role = environ['AX_HARNESS2_ROLE']
    tools = make_tools({'AX_DELEGATION_URL': environ['AX_HARNESS2_URL'],
        'AX_DELEGATION_TOKEN': environ['AX_HARNESS2_TOKEN'],
        'AX_DELEGATION_ROLES': json.dumps([role]), 'AX_DELEGATION_POLL_SECONDS': '0.1'},
        probe={'prompt': prompt, 'timeout_seconds': min(300, timeout_seconds)})
    return json.loads(tools['delegate_task']['call']({'role': role, 'task': task},
        timeout_seconds=timeout_seconds, call_id=call_id))


class BoundedHTTPTransport(httpx.AsyncHTTPTransport):
    """Bound responses before the SDK parses JSON; retain its transport and models."""

    async def handle_async_request(self, request):
        response = await super().handle_async_request(request)
        try:
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content.extend(chunk)
                if len(content) > RUNTIME["limits"]["history_bytes"] + 4096:
                    raise ValueError("A2A response exceeds the resource limit")
            return httpx.Response(response.status_code, headers={key: value
                for key, value in response.headers.items()
                if key.lower() not in {"content-encoding", "content-length"}}, content=bytes(content))
        finally:
            await response.aclose()
