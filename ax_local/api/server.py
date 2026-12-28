"""Run the existing HTTP API against local AX tasks using each role's profile."""

from __future__ import annotations

import json
import os
import secrets
import signal
import subprocess
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from popot_agents.orchestrator.main import AgentProfile, create_server, load_dotenv, load_roles
from ax_local.config import AX_CONFIG
from popot_agents.runtime_config import RUNTIME, validate_harness2_improver
from popot_agents.workflow_config import POLICY as WORKFLOW_POLICY, role_policy
from . import github_webhook
from .model_routes import LiveModelRoutes, RouteNotificationServer
from .provider_proxy import network_address_toward, provider_reachable, resolve_provider, start_proxy
from .ax_runner import AxAgentRunner
from .cron import CronScheduler
from .delegation import DelegationService, start_a2a_server
from .worker_queue import WorkerQueue
from .worker_pool import KubernetesWorkerPool, WorkerPoolController, memory_worker_limit
from .web_access import WebAccess


ROOT = Path(__file__).resolve().parents[2]


def kind_control_plane_host(context: str) -> str:
    if not context.startswith("kind-"):
        raise ValueError("AX context must use a local kind cluster")
    return f"{context.removeprefix('kind-')}-control-plane"


def configure_ax_server_tunnel(context: str, atespace: str) -> None:
    """Warm the managed tunnel. The CLI checks and reconnects it on each invocation."""
    if os.environ.get('AX_SERVER'):
        return
    subprocess.run(['ax', f'--context={context}', f'--atespace={atespace}',
                    'get', 'tasks'], check=True, capture_output=True, text=True,
                   timeout=AX_CONFIG['cli_timeout_seconds'])


def profile_model(profile):
    variable = profile.get('model_env')
    if variable:
        return os.getenv(variable, '').strip()
    return profile.get('environment', {}).get('HARNESS_MODEL', '').strip()


def configure_harness2(roles, profiles, runners, routes):
    if not any(config.get('harness2', {}).get('enabled') for config in roles.values()):
        return
    profile = os.getenv('HARNESS2_IMPROVER_PROFILE', '').strip() or 'omniroute_free'
    if profile not in profiles:
        raise ValueError('HARNESS2_IMPROVER_PROFILE must name a profile from config/agents.json; '
                         'use HARNESS2_IMPROVER_MODEL for a model or combo')
    configured_model = profile_model(profiles[profile])
    model = os.getenv('HARNESS2_IMPROVER_MODEL', '').strip() or configured_model
    if profile == 'ollama_cloud' and model != configured_model:
        raise ValueError('Harness2 with ollama_cloud must use OLLAMA_CLOUD_MODEL')
    selected = resolve_provider(profile, model, profiles, os.environ)
    validate_harness2_improver(profile, model)
    token = secrets.token_urlsafe(32)
    routes[token] = selected
    for runner in runners.values():
        runner.harness2_environment = {
            'HARNESS2_IMPROVER_MODEL': model, 'HARNESS2_IMPROVER_PROFILE': profile, 'HARNESS2_PROXY_TOKEN': token,
            'HARNESS2_MODEL_PARAMETERS_JSON': json.dumps(profiles[profile].get('model_parameters', {})),
        }


def configure_delegation(server, roles, policy, runners):
    server.delegation = None
    if policy["enabled"]:
        host = urlsplit(os.environ["AX_LOCAL_BASE_URL"]).hostname
        server.delegation = DelegationService(
            roles, policy, runners, server.store, f"http://{host}:{policy['port']}")
        if 'project_operator' in roles:
            from .holmes_incidents import IncidentMonitor
            from .project_operator import ProjectOperations
            server.delegation.operations = ProjectOperations(roles, server.store)
            server.incidents = IncidentMonitor(server.delegation.operations)
        for runner in runners.values():
            runner.delegation = server.delegation


def _select_profiles(profiles, roles):
    configured_profiles = {config['agent'] for config in roles.values()}
    local_model_env = profiles.get('ollama_local', {}).get('model_env')
    if local_model_env and os.getenv(local_model_env, '').strip():
        configured_profiles.add('ollama_local')
    if os.getenv('SOPHEA_API_KEY') and profile_model(profiles.get('sophea', {})):
        configured_profiles.add('sophea')
    primary = os.getenv('AX_PRIMARY_PROFILE', '').strip()
    if primary:
        if primary not in profiles:
            raise ValueError(f'Unknown AX_PRIMARY_PROFILE: {primary}')
        configured_profiles.add(primary)
        for config in roles.values():
            config['agent'] = primary
    return configured_profiles, primary


def _configure_runners(configured_profiles, primary, profiles, image, queue, runners, routes):
    for name in sorted(configured_profiles):
        profile = profiles[name]
        model = profile_model(profile)
        if primary and name != primary:
            # Saved sessions retain their original profile when its connection is configured.
            key = profile.get('environment', {}).get('HARNESS_API_KEY_ENV')
            if not model or (key and not os.getenv(key)):
                continue
        selected = resolve_provider(name, model, profiles, os.environ)
        token = secrets.token_urlsafe(32)
        routes[token] = selected
        runners[name] = AxAgentRunner(
            image=image, model=selected.model, base_url=os.environ['AX_LOCAL_BASE_URL'],
            context=AX_CONFIG['context'], proxy_token=token,
            model_parameters=profile.get('model_parameters'), worker_queue=queue,
            upstream_host=urlsplit(selected.base_url).hostname, model_provider=selected.name)
        runners[name].network_probe = partial(provider_reachable, selected.base_url)


def _session_store():
    backend = os.getenv("AX_LOCAL_SESSION_BACKEND", AX_CONFIG["session_backend"])
    if backend == "postgres":
        from popot_agents.orchestrator.postgres_session_store import PostgresSessionStore
        return PostgresSessionStore()
    elif backend == "file":
        return None
    raise ValueError("AX_LOCAL_SESSION_BACKEND must be postgres or file")


def make_server():
    image = os.environ["AX_LOCAL_WORKER_IMAGE"]
    profiles = json.loads((ROOT / "config" / "agents.json").read_text(encoding="utf-8"))
    roles = load_roles(ROOT / "config" / "roles",
                       {name: AgentProfile(**profile) for name, profile in profiles.items()})
    if not roles:
        raise ValueError("AX requires at least one configured role")
    if RUNTIME['mcp']['default_role'] not in roles:
        raise ValueError('mcp.default_role must name a configured role')
    depth = AX_CONFIG['delegation']['max_depth'] if AX_CONFIG['delegation']['enabled'] else 0
    if any(role_policy(config) for config in roles.values()) and WORKFLOW_POLICY['max_concurrent'] * (depth + 1) > AX_CONFIG['max_workers']:
        raise ValueError('workflow concurrency/delegation depth exceeds worker capacity')
    queue = WorkerQueue(AX_CONFIG['max_workers'], AX_CONFIG['worker_queue_timeout_seconds'])
    runners, routes = {}, {}
    configured_profiles, primary = _select_profiles(profiles, roles)
    _configure_runners(configured_profiles, primary, profiles, image, queue, runners, routes)
    configure_harness2(roles, profiles, runners, routes)
    policy = AX_CONFIG["delegation"]
    for name, config in roles.items():
        config["_ax_role"] = name
        if policy["enabled"] and config.get("allowed_roles"):
            config["timeout_seconds"] = max(config.get("timeout_seconds", 60),
                                            policy["turn_timeout_seconds"])
    store = _session_store()
    server = create_server(
        runners,
        host=os.getenv("AX_LOCAL_BIND_HOST", "127.0.0.1"),
        port=int(os.getenv("AX_LOCAL_API_PORT", "8002")),
        session_dir=ROOT / "ax_local" / ".local" / "sessions",
        idle_seconds=RUNTIME["sessions"]["default_idle_seconds"],
        roles=roles, store=store,
    )
    server.roles = roles
    server.model_routes = LiveModelRoutes()
    for runner in runners.values():
        runner.model_routes = server.model_routes
    server.provider_routes = routes
    configure_delegation(server, roles, policy, runners)
    server.cron = CronScheduler(roles, runners, server.store)
    return server


def main() -> None:
    load_dotenv(ROOT / ".env")
    local = ROOT / "ax_local" / ".local"
    os.environ["PATH"] = str(local / "bin") + os.pathsep + os.environ.get("PATH", "")
    image_file = Path(os.getenv("AX_LOCAL_WORKER_IMAGE_FILE", str(local / "worker-image")))
    if "AX_LOCAL_WORKER_IMAGE" not in os.environ and image_file.is_file():
        os.environ["AX_LOCAL_WORKER_IMAGE"] = image_file.read_text(encoding="utf-8").strip()
    if not os.getenv("AX_LOCAL_WORKER_IMAGE"):
        raise SystemExit("AX worker image is missing; run ax_local/bootstrap.sh first")
    os.environ["PGHOST"] = os.getenv("AX_LOCAL_PGHOST", "127.0.0.1")
    os.environ["PGPORT"] = os.getenv("AX_LOCAL_PGPORT", "15432")
    os.environ["PGUSER"] = os.getenv("AX_LOCAL_PGUSER", "popot")
    os.environ["PGDATABASE"] = os.getenv("AX_LOCAL_PGDATABASE", "popot_agents_ax")
    password = os.getenv("AX_LOCAL_PGPASSWORD") or os.getenv("POPOT_DB_PASSWORD")
    if password:
        os.environ["PGPASSWORD"] = password
    kubeconfig = Path(os.getenv("AX_LOCAL_KUBECONFIG", str(local / "kubeconfig"))).resolve()
    if not kubeconfig.is_file():
        raise SystemExit("AX local kubeconfig is missing; run ax_local/bootstrap.sh first")
    os.environ["KUBECONFIG"] = str(kubeconfig)
    context = AX_CONFIG["context"]
    kind_ip = network_address_toward(kind_control_plane_host(context), 6443)
    local_base = urlunsplit(("http", f"popot-api.internal:{AX_CONFIG['proxy']['port']}", "/v1", "", ""))
    os.environ["AX_LOCAL_BASE_URL"] = local_base
    os.environ["AX_LOCAL_BIND_HOST"] = network_address_toward("db", 5432)
    run_server(context, kind_ip, kubeconfig)


def _run_server(context, kind_ip, kubeconfig):
    """Start the AX API server and return running components."""
    proxy = a2a = worker_pool = tracer = None
    server = make_server()
    server.route_notifications = None
    try:
        if socket_path := os.getenv('POPOT_MODEL_ROUTE_SOCKET'):
            notifications = RouteNotificationServer(socket_path, server.model_routes)
            try:
                notifications.start()
            except Exception:
                notifications.server_close()
                raise
            server.route_notifications = notifications
        from .phoenix import PhoenixTracer, load_config
        tracing = load_config()
        if tracing['enabled']:
            tracer = PhoenixTracer(tracing, api_key=os.getenv(tracing['api_key_env'], ''), store=server.store)
            server.tracer = tracer
            server.cron.tracer = tracer
            if server.delegation:
                server.delegation.tracer = tracer
        configure_ax_server_tunnel(context, AX_CONFIG['atespace'])
        web = WebAccess(os.environ['OLLAMA_API_KEY']) if os.getenv('OLLAMA_API_KEY') else None
        proxy = start_proxy(server.provider_routes, host=kind_ip, tracer=tracer, model_routes=server.model_routes,
                            web=web)
        worker_pool = WorkerPoolController(
            KubernetesWorkerPool(context, AX_CONFIG['worker_namespace'], AX_CONFIG['worker_pool_name'], kubeconfig),
            warm_workers=AX_CONFIG['warm_workers'], max_workers=AX_CONFIG['max_workers'],
            idle_seconds=AX_CONFIG['worker_pool_idle_seconds'], capacity_limit=memory_worker_limit)
        for runner in server.worker_managers:
            runner.worker_pool = worker_pool
            runner.web_token = web.token if web else None
            if getattr(runner, 'harness2_environment', None) and os.getenv('COGNEE_PASSWORD'):
                from popot_agents.worker.cognee_memory import CogneeMemory
                from .harness2_feedback import ReflectionQueue

                root = Path(os.getenv('AX_WORKER_LEASE_DIR') or ROOT / 'ax_local' / '.local')
                try:
                    memory = CogneeMemory(os.environ['COGNEE_API_URL'], os.environ['COGNEE_PASSWORD'])
                    feedback = ReflectionQueue(root / 'harness2' / runner.model_provider, runner, memory)
                    feedback.start()
                    runner.harness2_feedback = feedback
                except (KeyError, ValueError, OSError) as exc:
                    print(f'Harness2 reflection unavailable: {type(exc).__name__}', flush=True)
        # Let startup cleanup finish before orphan reconciliation claims leases.
        if server.delegation:
            server.delegation.recover_interrupted()
        server.cron.recover_interrupted()
        worker_pool.start()
        if incidents := getattr(server, 'incidents', None):
            server.cron.worker_unavailable = incidents.worker_unavailable
            incidents.start(worker_pool)
        if server.delegation:
            a2a = start_a2a_server(server.delegation, kind_ip, AX_CONFIG["delegation"]["port"])
            server.delegation.graph.thread.start()
        server.github_webhook = github_webhook.start(server)
        server.cron.start()
        server.workflow_cards = []
        for variable in ('AX_TERMINAL_SOCKET', 'AX_SESSIONS_SOCKET'):
            if path := os.getenv(variable):
                from .workflow_cards import WorkflowCards
                cards = WorkflowCards(path, server, dashboard=variable == 'AX_SESSIONS_SOCKET')
                cards.start()
                server.workflow_cards.append(cards)
    except Exception:
        _close_server_components(server, worker_pool, proxy, tracer, a2a=a2a)
        raise
    return server, worker_pool, proxy, a2a, tracer


def _close_server_components(server, worker_pool, proxy, tracer, a2a=None):
    """Close started components in reverse startup order; tolerate absent ones."""
    for runner in getattr(server, 'worker_managers', ()):
        if feedback := getattr(runner, 'harness2_feedback', None):
            feedback.close()
    if incidents := getattr(server, 'incidents', None):
        incidents.close()
    if server is not None and (listener := getattr(server, 'github_webhook', None)):
        listener.shutdown()
        listener.server_close()
    if worker_pool:
        worker_pool.close()
    if a2a:
        a2a.server_close()
    if server is not None:
        for cards in getattr(server, 'workflow_cards', ()):
            cards.shutdown()
            cards.server_close()
        if notifications := getattr(server, 'route_notifications', None):
            notifications.shutdown()
            notifications.server_close()
        if hasattr(server, 'cron'):
            server.cron.close()
        if server.delegation:
            server.delegation.close()
        server.server_close()
    if proxy:
        proxy.shutdown()
        proxy.server_close()
    if tracer:
        tracer.close()


def stop_on_sigterm(_signum, _frame):
    raise KeyboardInterrupt


def run_server(context, kind_ip, kubeconfig):
    """Start the AX API server and serve until interrupted."""
    server, worker_pool, proxy, a2a, tracer = _run_server(context, kind_ip, kubeconfig)
    try:
        previous_handler = signal.signal(signal.SIGTERM, stop_on_sigterm)
        try:
            print(f"AX API: http://{server.server_address[0]}:{server.server_port} "
                  f"profiles={','.join(provider.name for provider in server.provider_routes.values())}",
                  flush=True)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            signal.signal(signal.SIGTERM, previous_handler)
    finally:
        _close_server_components(server, worker_pool, proxy, tracer, a2a=a2a)


if __name__ == "__main__":
    main()
