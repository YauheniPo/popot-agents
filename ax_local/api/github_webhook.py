"""Receive signed GitHub events on a dedicated local listener, isolated from /messages."""

import hashlib
import hmac
import json
import os
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from popot_agents.orchestrator.workflow import WorkflowRun
from popot_agents.prompts import render_prompt
from popot_agents.workflow_config import role_policy


def _target(event, data, automatic):
    action = data.get('action')
    if event == 'issue_comment' and action == 'created':
        if data['comment']['body'].strip() != '/ax run':
            return None
        issue = data['issue']
        return issue, 'pull' if 'pull_request' in issue else 'issues', None
    if event in ('issues', 'pull_request') and action == 'labeled' and data['label']['name'] == 'agent:run':
        if event == 'issues':
            return data['issue'], 'issues', None
        pr = data['pull_request']
        if pr['head']['repo']['id'] == data['repository']['id']:
            return pr, 'pull', None
    if automatic:
        return _automatic_target(event, data)
    return None


def _automatic_target(event, data):
    if event == 'pull_request_review_comment' and data['action'] == 'created':
        pr = data['pull_request']
        if pr['head']['repo']['id'] == data['repository']['id']:
            return pr, 'pull', pr['head']['sha']
    if event == 'workflow_run' and data['action'] == 'completed':
        run = data['workflow_run']
        if (run['conclusion'] == 'failure' and run['event'] == 'pull_request'
                and run['head_repository']['id'] == data['repository']['id']
                and len(run['pull_requests']) == 1):
            pr = run['pull_requests'][0]
            if pr['head']['sha'] == run['head_sha']:
                return pr, 'pull', run['head_sha']
    return None


def task(event, data, repository, users, automatic):
    sender = data['sender']
    if (data['repository']['full_name'].lower() != repository or sender['type'] != 'User'
            or sender['login'].lower() not in users):
        return None
    target = _target(event, data, automatic)
    if not target:
        return None
    item, kind, sha = target
    number = item['number']
    if type(number) is not int or number < 1 or item.get('state', 'open') != 'open':
        return None
    url = f'https://github.com/{repository}/{kind}/{number}'
    if event in ('workflow_run', 'pull_request_review_comment'):
        if not isinstance(sha, str) or not re.fullmatch('[a-f0-9]{40}', sha):
            return None
        source = data['workflow_run' if event == 'workflow_run' else 'comment']['id']
        if type(source) is not int or source < 1:
            return None
        return 'qa_engineer', render_prompt('workflow/github_check', url=url, event=event, source=source, sha=sha), url
    return 'planner', render_prompt('workflow/github_run', url=url), url


def _assessment_config(config):
    # Automatic events can inspect GitHub and checks, but cannot dispatch writers or run a shell.
    servers = {name: server for name, server in config['mcpServers'].items() if name in ('github', 'sonarqube')}
    return {**config, '_disable_delegation': True, 'allowed_roles': [], 'mcpServers': servers,
            'permissions': {**config['permissions'], 'shell': False},
            'tools': [name for name in config['tools'] if name in ('read_tool_output', 'pr_readiness')],
            'instructions': config['instructions'] + '\n\n' + render_prompt('delegation/disabled')}


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(8)

    def _reply(self, code, **body):
        content = json.dumps(body).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self):
        if self.path != '/github/webhook':
            return self._reply(404)
        length = self.headers.get('Content-Length', '')
        if (self.headers.get_content_type() != 'application/json' or self.headers.get('Transfer-Encoding')
                or not re.fullmatch(r'\d{1,8}', length, re.ASCII) or not 0 < int(length) <= 2_000_000):
            return self._reply(400)
        raw = self.rfile.read(int(length))
        signature = 'sha256=' + hmac.digest(self.server.secret, raw, 'sha256').hex()
        supplied = self.headers.get('X-Hub-Signature-256', '')
        if not supplied.isascii() or not hmac.compare_digest(signature, supplied):
            return self._reply(403)
        event = self.headers.get('X-GitHub-Event')
        try:
            delivery = str(uuid.UUID(self.headers.get('X-GitHub-Delivery', '')))
            data = json.loads(raw)
            if event == 'ping':
                return self._reply(200, status='pong')
            selected = task(event, data, self.server.repository, self.server.users, self.server.automatic)
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return self._reply(400)
        if not selected:
            return self._reply(200, status='ignored')
        role, message, url = selected
        config = self.server.roles[role]
        if role == 'qa_engineer':
            config = _assessment_config(config)
        flow = WorkflowRun(role_policy(config), message)
        flow.meta.update(phase='queued', request_id='github-' + delivery,
                         github={'delivery': delivery, 'event': event, 'url': url})
        try:
            sid, created = self.server.ax.store.enqueue_github(
                delivery, hashlib.sha256(raw).hexdigest(), role,
                {**config, '_workflow': flow.meta, '_retain_history': True})
        except OSError:
            return self._reply(503)
        if created:
            self.server.ax._workflow_recover_at = 0
        self._reply(202 if created else 200, sessionId=sid, status='queued' if created else 'duplicate')


def start(ax, port=8004):
    secret = os.getenv('AX_GITHUB_WEBHOOK_SECRET', '')
    if not secret:
        return None
    repository = os.getenv('AX_GITHUB_WEBHOOK_REPOSITORY', '').lower()
    users = {u.strip().lower() for u in os.getenv('AX_GITHUB_WEBHOOK_USERS', '').split(',') if u.strip()}
    if (not re.fullmatch(r'[a-z0-9-]+/[a-z0-9._-]+', repository) or not users
            or not hasattr(ax.store, 'enqueue_github')):
        raise ValueError('GitHub webhooks require PostgreSQL, a repository and trusted users')
    automatic = os.getenv('AX_GITHUB_WEBHOOK_AUTOMATIC') == '1'
    if 'planner' not in ax.roles or (automatic and 'qa_engineer' not in ax.roles):
        raise ValueError('Missing AX role for GitHub webhooks')
    listener = ThreadingHTTPServer((ax.server_address[0], port), Handler)
    listener.secret = secret.encode()
    listener.repository = repository
    listener.users = users
    listener.automatic = automatic
    listener.ax = ax
    listener.roles = ax.roles
    threading.Thread(target=listener.serve_forever, name='github-webhook', daemon=True).start()
    return listener
