"""Official A2A transport around the existing AX execution and role policy."""

import asyncio
import json
import socket
import threading
import time
from urllib.parse import urlsplit, urlunsplit

import uvicorn
from google.protobuf.json_format import MessageToDict, ParseDict
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from a2a.server.request_handlers.request_handler import RequestHandler, validate_request_params
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.types import a2a_pb2 as types
from a2a.utils import errors

from popot_agents.runtime_config import RUNTIME
from .delegation import ACTIVE, A2AError


class AXRequestHandler(RequestHandler):
    def __init__(self, service, role):
        self.service, self.role = service, role

    async def _dispatch(self, method, params, context):
        authorization = context.state["headers"].get("authorization", "")
        token = authorization[7:] if authorization.startswith("Bearer ") else ""
        try:
            return await asyncio.to_thread(self.service.dispatch, token, self.role, method,
                                           MessageToDict(params))
        except A2AError as exc:
            error = {-32001: errors.TaskNotFoundError,
                     -32002: errors.TaskNotCancelableError}.get(exc.code, errors.InvalidParamsError)
            raise error(str(exc)) from None
        except Exception:
            # The SDK serializes error messages: do not forward storage exceptions.
            raise errors.InternalError("delegation storage unavailable") from None

    @validate_request_params
    async def on_message_send(self, params, context):
        config = params.configuration
        if config.HasField("task_push_notification_config"):
            raise errors.PushNotificationNotSupportedError()
        if config.accepted_output_modes and "text/plain" not in config.accepted_output_modes:
            raise errors.ContentTypeNotSupportedError()
        task = (await self._dispatch("SendMessage", params, context))["task"]
        # A2A 1.0 uses returnImmediately, unlike the earlier blocking field.
        if not config.return_immediately:
            while task["status"]["state"] in ACTIVE:
                await asyncio.sleep(self.service.policy["poll_interval_seconds"])
                task = await self._dispatch("GetTask", types.GetTaskRequest(id=task["id"]), context)
        return ParseDict(task, types.Task())

    @validate_request_params
    async def on_get_task(self, params, context):
        return ParseDict(await self._dispatch("GetTask", params, context), types.Task())

    @validate_request_params
    async def on_cancel_task(self, params, context):
        return ParseDict(await self._dispatch("CancelTask", params, context), types.Task())

    async def on_list_tasks(self, params, context):
        raise errors.UnsupportedOperationError()

    async def on_message_send_stream(self, params, context):
        raise errors.UnsupportedOperationError("Streaming is not enabled")
        yield

    async def on_subscribe_to_task(self, params, context):
        raise errors.UnsupportedOperationError("Streaming is not enabled")
        yield

    async def on_create_task_push_notification_config(self, params, context):
        raise errors.PushNotificationNotSupportedError()

    async def on_get_task_push_notification_config(self, params, context):
        raise errors.PushNotificationNotSupportedError()

    async def on_list_task_push_notification_configs(self, params, context):
        raise errors.PushNotificationNotSupportedError()

    async def on_delete_task_push_notification_config(self, params, context):
        raise errors.PushNotificationNotSupportedError()

    async def on_get_extended_agent_card(self, params, context):
        raise errors.ExtendedAgentCardNotConfiguredError()


class DelegationBoundary:
    """Keep actor authorization and bounded request reads outside the protocol."""

    def __init__(self, app, service):
        self.app, self.service = app, service

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            return await self.app(scope, receive, send)
        operator = scope['path'] == '/operations'
        interventions = scope['path'] in {'/interventions', '/publications', '/test-index'}
        role = scope["path"].removeprefix("/a2a/")
        if not operator and not interventions and (scope["path"] != f"/a2a/{role}" or role not in self.service.roles):
            return await JSONResponse({}, status_code=404)(scope, receive, send)
        headers = dict(scope["headers"])
        authorization = headers.get(b"authorization", b"").decode("latin-1")
        token = authorization[7:] if authorization.startswith("Bearer ") else ""
        try:
            if operator:
                self.service.authorized_operator(token)
            elif interventions:
                self.service.authorized_interventions(token)
            else:
                self.service._authorized(token, role)
        except A2AError:
            return await JSONResponse({}, status_code=403)(scope, receive, send)

        async def read_body():
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return None
                body.extend(message.get("body", b""))
                if len(body) > RUNTIME["limits"]["request_bytes"]:
                    return False
                if not message.get("more_body", False):
                    return bytes(body)

        try:
            body = await asyncio.wait_for(read_body(), timeout=5)
        except asyncio.TimeoutError:
            return await JSONResponse({}, status_code=408)(scope, receive, send)
        if body is None:
            return
        if body is False:
            return await JSONResponse({}, status_code=413)(scope, receive, send)
        delivered = False

        async def replay():
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        return await self.app(scope, replay, send)


def execute_operation(service, token, body):
    grant = service.authorized_operator(token)
    if not isinstance(body, dict) or not isinstance(body.get('params', {}), dict):
        raise ValueError('operator request must contain an object')
    params = body.get('params', {})
    method = body.get('method')
    if method == 'inspect':
        return service.operations.inspect(params.get('kind'), params.get('parameters', {}),
            actor=grant.session_id, request_id=str(body.get('request_id', ''))[:200])
    if method == 'propose_change':
        return service.operations.propose(grant.session_id, params)
    if method == 'apply_change':
        return service.operations.apply(grant.session_id, params.get('plan_id'),
            approved=grant.approved_change, authorize=lambda: service.authorized_operator(token))
    raise ValueError('unknown operator method')



async def _interventions_handler(service, call):
    authorization = call.headers.get('authorization', '')
    token = authorization[7:] if authorization.startswith('Bearer ') else ''
    try:
        items = await asyncio.to_thread(service.pending_interventions, token)
        return JSONResponse({'interventions': items})
    except A2AError:
        return JSONResponse({}, status_code=403)
    except OSError:
        return JSONResponse({}, status_code=502)

async def _operations_handler(service, call):
    from .project_operator import safe_result
    authorization = call.headers.get('authorization', '')
    token = authorization[7:] if authorization.startswith('Bearer ') else ''

    try:
        result = safe_result(await asyncio.to_thread(execute_operation, service, token, await call.json()))
        encoded = json.dumps(result, ensure_ascii=False)
        if len(encoded) > RUNTIME['limits']['tool_output_chars']:
            result = {'truncated':True,'preview':encoded[:RUNTIME['limits']['tool_output_chars']-300],
                      'message':'Narrow the request or query to inspect the omitted data.'}
        return JSONResponse(result)
    except A2AError:
        return JSONResponse({'isError':True,'error':'operator capability expired'},status_code=403)
    except ValueError as exc:
        return JSONResponse({'isError':True,'error':str(exc)[:300]},status_code=400)
    except Exception as exc:
        return JSONResponse({'isError':True,'error_type':type(exc).__name__,
                             'error':'Project operation failed; inspect service health'},status_code=502)


async def _test_index(service, call):
    """Opaque data only, scoped to the server's PR assignment. Never open a worker database here."""
    body = await call.body()
    try:
        grant = service.authorized_interventions(call.headers.get('authorization', '')[7:])
    except A2AError:
        return Response(status_code=403)
    run = grant.run
    repository = run and (run.metadata.get('pr_requirements') or {}).get('repository')
    if (not repository or 'popot_adaptive' not in grant.config.get('git_checks', [])
            or call.headers.get('x-repository') != repository.lower()):
        return Response(status_code=403)
    key = repository.lower()
    with service.lock:
        if body:
            service.test_indexes.pop(key, None)
            service.test_indexes[key] = body
            if len(service.test_indexes) > 4:
                service.test_indexes.pop(next(iter(service.test_indexes)))
            return Response(status_code=204)
        return Response(service.test_indexes.get(key, b''))


def create_a2a_app(service):
    async def test_index(call):
        return await _test_index(service, call)

    async def interventions(call):
        return await _interventions_handler(service, call)

    async def publications(call):
        from .publications import publication_request
        try:
            token = call.headers['authorization'][7:]
            grant = service.authorized_interventions(token)
            result = await asyncio.to_thread(publication_request, service.store, grant, await call.json())
            return JSONResponse(result)
        except ValueError:
            return JSONResponse({}, status_code=403)
        except OSError:
            return JSONResponse({}, status_code=503)

    async def operations(call):
        return await _operations_handler(service, call)

    routes = [Route('/operations', operations, methods=['POST']),
              Route('/test-index', test_index, methods=['POST']),
              Route('/publications', publications, methods=['POST']),
              Route('/interventions', interventions, methods=['POST'])]
    for role in service.roles:
        prefix = f"/a2a/{role}"
        card = ParseDict(service.card(role), types.AgentCard())
        routes.extend(create_agent_card_routes(card, card_url=prefix + "/.well-known/agent-card.json"))
        routes.extend(create_jsonrpc_routes(AXRequestHandler(service, role), prefix))
    return DelegationBoundary(Starlette(routes=routes), service)


class A2AServer:
    """Run the SDK ASGI routes alongside the synchronous local API."""

    def __init__(self, service, host, port):
        self.socket = socket.socket()
        try:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.socket.bind((host, port))
            self.server_address = self.socket.getsockname()
            self.server_port = self.server_address[1]
            if port == 0:
                current = urlsplit(service.base_url)
                service.base_url = urlunsplit((current.scheme or "http",
                                                f"{current.hostname or host}:{self.server_port}", "", "", ""))
            app = create_a2a_app(service)
            self.server = uvicorn.Server(uvicorn.Config(
                app, log_config=None, access_log=False, log_level="warning", lifespan="off",
                loop="asyncio", http="h11", ws="none", limit_concurrency=64,
                timeout_keep_alive=5, timeout_graceful_shutdown=5))
            self.thread = threading.Thread(target=self.server.run,
                                           kwargs={"sockets": [self.socket]}, daemon=True,
                                           name="popot-a2a")
            self.thread.start()
            deadline = time.monotonic() + 10
            while not self.server.started:
                if not self.thread.is_alive() or time.monotonic() >= deadline:
                    self.shutdown()
                    raise RuntimeError("A2A server did not start")
                time.sleep(0.01)
        except BaseException:
            self.socket.close()
            raise

    def shutdown(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)
        if self.thread.is_alive():
            raise RuntimeError("A2A server did not stop")

    def server_close(self):
        self.shutdown()
        self.socket.close()
