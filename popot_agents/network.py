"""Credential-free network checks for workflow dependencies."""
import os
import socket
from urllib.parse import urlsplit


class NetworkSetupUnavailable(RuntimeError):
    """The workflow can pause before the first Pi callback."""


READINESS_URLS = {'github_api': 'https://api.github.com', 'sonarcloud': 'https://sonarcloud.io'}


def service_url(name, servers):
    """Resolve only configured dependencies. Never accept a URL from a checkpoint."""
    if name == 'sonarcloud' and 'sonarqube' in servers:
        return READINESS_URLS[name]
    if name == 'cognee' and name in servers:
        return os.environ.get('COGNEE_API_URL', 'http://host.docker.internal:3001')
    if name in ('github', 'sonarqube'):
        return servers.get(name, {}).get('url')


def reachable(base_url, timeout=4):
    """Probe the configured endpoint without sending credentials or a prompt."""
    url = urlsplit(base_url)
    port = url.port or (443 if url.scheme == 'https' else 80)
    try:
        with socket.create_connection((url.hostname, port), timeout=timeout) as connection:
            # A sandbox gateway may accept locally before the upstream refuses.
            connection.settimeout(min(timeout, 0.25))
            try:
                return bool(connection.recv(1, socket.MSG_PEEK))
            except TimeoutError:
                return True
    except OSError:
        return False
