"""Apply repository-owned OmniRoute configuration through its management API."""

import argparse
import copy
from graphlib import CycleError, TopologicalSorter
import hashlib
import hmac
import http.cookiejar
import json
import os
from pathlib import Path
import sys
import tempfile
from urllib import error, request
from urllib.parse import quote, urlsplit
import uuid


ROOT = Path(__file__).resolve().parents[1]


class ProvisionError(RuntimeError):
    pass


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise error.HTTPError(req.full_url, code, 'Redirect refused', headers, fp)


class Api:
    def __init__(self, url, *, timeout=60):
        parsed = urlsplit(url)
        if parsed.scheme not in ('http', 'https') or not parsed.hostname \
                or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ProvisionError('OMNIROUTE_URL must be an HTTP(S) URL without credentials')
        self.url = url.rstrip('/')
        self.timeout = timeout
        self.opener = request.build_opener(
            NoRedirect(), request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def request(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        call = request.Request(self.url + path, data=data, method=method,
                               headers={'Content-Type': 'application/json'})
        try:
            with self.opener.open(call, timeout=self.timeout) as response:
                return json.load(response)
        except error.HTTPError as exc:
            # Management responses can echo submitted credentials. Never log them.
            exc.close()
            raise ProvisionError(f'{method} {path} failed (HTTP {exc.code})') from None
        except OSError:
            raise ProvisionError(f'{method} {path} failed: connection unavailable') from None
        except ValueError:
            raise ProvisionError(f'{method} {path} returned invalid JSON') from None


def contains(actual, expected):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            key in actual and contains(actual[key], value) for key, value in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            contains(a, e) for a, e in zip(actual, expected))
    return actual == expected


def named(items, name):
    matches = [item for item in items if item.get('name') == name]
    if len(matches) > 1:
        raise ProvisionError('Duplicate managed name; resolve it before provisioning')
    return matches[0] if matches else None


def _read_config_file(path: Path, label: str, base: Path) -> str:
    """Read a config file whose CLI-supplied path is confined to a safe tree.

    CLI arguments such as --config/--combos/--evals-config are untrusted input
    (they can be injected by an LLM). The resolved path is confined to `base`
    (the repository root) or the system temporary directory (ad-hoc config
    files passed on the command line). Anything else - path traversal with
    ``..``, symlinks, or absolute system files such as /etc/passwd - is
    rejected, which blocks path-traversal reads of arbitrary files.
    """
    if ".." in path.parts:
        raise ProvisionError("%s must not traverse directories" % label)
    resolved = path.resolve()
    try:
        resolved.relative_to(base)
    except ValueError:
        try:
            resolved.relative_to(Path(tempfile.gettempdir()).resolve())
        except ValueError:
            raise ProvisionError("%s must point inside %s" % (label, base))
    return resolved.read_text()


def secret(environ, name):
    if not isinstance(name, str) or not name or not environ.get(name, '').strip():
        raise ProvisionError(f'Missing required secret: {name}')
    return environ[name]


def key_matches(key, value):
    return hmac.compare_digest(str(key.get('key', '')).encode(), value.encode()) or \
        hmac.compare_digest(str(key.get('keyHash', '')),
                            hashlib.sha256(value.encode()).hexdigest())


def resolve_combo(name, combo, defaults):
    result = copy.deepcopy(combo)
    result.setdefault('name', name)
    if 'strategy' in defaults:
        result.setdefault('strategy', defaults['strategy'])
    result['config'] = {**defaults.get('config', {}), **result.get('config', {})}
    result['config'].setdefault('maxGlobalAttempts', len(result.get('models', [])))
    return result


def _order_combo_dependencies(combos):
    try:
        order = tuple(TopologicalSorter({name: [target['comboName'] for target in combo['models']
                                              if target.get('kind') == 'combo-ref']
                                        for name, combo in combos.items()}).static_order())
    except CycleError:
        raise ProvisionError('Combo references must not contain cycles') from None
    # Provision referenced combos before their callers, regardless of JSON key order.
    ordered = {name: combos[name] for name in order}
    combos.clear()
    combos.update(ordered)


def _combo_model_targets(name, combo, combos, providers):
    if combo.get('name') != name or not combo.get('models'):
        raise ProvisionError('Each combo must have its configured name and model targets')
    for target in combo['models']:
        if target.get('kind') == 'combo-ref':
            if target.get('comboName') not in combos:
                raise ProvisionError('Combo references must name a configured combo')
            continue
        provider = target.get('providerId')
        if target.get('kind') != 'model' or provider not in providers \
                or not target.get('model', '').startswith(provider + '/'):
            raise ProvisionError('Combo targets must reference configured providers')
        yield provider, target['model']


def configured_models(providers, combos):
    if not combos or not providers:
        raise ProvisionError('At least one provider and combo are required')
    if len({item['name'] for item in providers.values()}) != len(providers):
        raise ProvisionError('Managed provider names must be unique')
    used_providers, models = set(), []
    for name, combo in combos.items():
        for provider, model in _combo_model_targets(name, combo, combos, providers):
            used_providers.add(provider)
            models.append(model)
    if used_providers != set(providers):
        raise ProvisionError('Each configured provider must be used by a combo')

    _order_combo_dependencies(combos)
    return models


def resolve_provider_ids(api, before, providers):
    """Combo model names use public prefixes; connections use installation-specific node IDs."""
    ids = {}
    for prefix, item in providers.items():
        if 'node' not in item:
            ids[prefix] = prefix
            continue
        desired = {**item['node'], 'prefix': prefix}
        matches = [n for n in before.get('providerNodes', []) if n.get('prefix') == prefix]
        if not matches:
            node = api.request('POST', '/api/provider-nodes', desired)['node']
        elif len(matches) == 1:
            node = matches[0]
        else:
            raise ProvisionError(f'Duplicate compatible provider prefix: {prefix}')
        if (not contains(node, {k: v for k, v in desired.items() if k != 'name'})
                or node.get('chatPath') or node.get('modelsPath') or node.get('customHeaders')):
            raise ProvisionError(f'Compatible provider {prefix} has unexpected endpoint settings')
        ids[prefix] = node['id']
    return ids


def existing_connections(before, providers, credentials, ids):
    existing_providers = {}
    for provider, item in providers.items():
        existing = named(before['providerConnections'], item['name'])
        if existing and existing['provider'] != ids[provider]:
            raise ProvisionError('Managed connection name belongs to another provider')
        if existing is None:
            existing = _matching_connection(before['providerConnections'], ids[provider], credentials[provider])
            if existing is not None:
                item['name'] = existing['name']
        if existing and 'node' in item and not _connection_endpoint_matches(existing, item['node']):
            raise ProvisionError(f'Compatible connection {provider} has unexpected endpoint settings')
        existing_providers[provider] = existing
    return existing_providers


def _matching_connection(connections, provider_id, credential):
    matches = [conn for conn in connections
               if conn.get('provider') == provider_id and hmac.compare_digest(
                   str(conn.get('apiKey', '')).encode(), credential.encode())]
    if len(matches) > 1:
        raise ProvisionError('Several connections match a provider secret; select a unique name')
    return matches[0] if matches else None


def _connection_endpoint_matches(connection, node):
    data = connection.get('providerSpecificData') or {}
    return (data.get('baseUrl') == node['baseUrl']
            and not any(data.get(field) for field in ('chatPath', 'modelsPath', 'customHeaders')))


def apply_settings(api, before, config):
    settings = config['settings']
    if not contains(before['settings'], settings):
        # The ordinary settings PATCH strips some persisted fields (cloudEnabled
        # in 3.8.51). The native partial JSON import preserves those settings.
        api.request('POST', '/api/settings/import-json', {'settings': settings})
    for section, path, method in (
            ('compression', '/api/settings/compression', 'PUT'),
            ('resilience', '/api/resilience', 'PATCH')):
        desired = config[section]
        if not contains(api.request('GET', path), desired):
            api.request(method, path, desired)
        if not contains(api.request('GET', path), desired):
            raise ProvisionError(f'{section} verification failed')


def apply_connections(api, providers, credentials, existing_providers, ids):
    connections = {}
    for provider, item in providers.items():
        desired = {'provider': ids[provider], 'name': item['name'], 'apiKey': credentials[provider]}
        existing = existing_providers[provider]
        changed = not contains(existing, desired)
        if existing is None:
            existing = api.request('POST', '/api/providers', desired)['connection']
        elif changed:
            api.request('PUT', '/api/providers/' + quote(existing['id'], safe=''),
                        {'name': item['name'], 'apiKey': credentials[provider]})
        if 'node' in item and (changed or existing.get('testStatus') == 'unknown'):
            # Retry a new connection's credential check if bootstrap was interrupted after creation.
            api.request('POST', '/api/providers/' + quote(existing['id'], safe='') + '/test', {})
        connections[provider] = existing['id']

    return connections


def _combo_update(combo, existing, inherit_compression):
    previous_config = existing.get('config') or {}
    body = {key: value for key, value in combo.items() if not contains(existing, {key: value})}
    if 'config' in body or inherit_compression and 'compressionMode' in previous_config:
        body['config'] = {**previous_config, **combo['config']}
        if inherit_compression:
            body['config'].pop('compressionMode', None)
    return body


def _apply_single_combo(api, combo, connections, existing_combos, ids):
    """Apply a single combo to the API."""
    for target in combo['models']:
        if target['kind'] == 'model':
            target['connectionId'] = connections[target['providerId']]
            target['providerId'] = ids[target['providerId']]
    existing = existing_combos[combo['name']]
    previous_config = (existing or {}).get('config') or {}
    inherit_compression = 'compressionMode' not in combo['config']
    if existing is None:
        api.request('POST', '/api/combos', combo)
    elif not contains(existing, combo) or inherit_compression and 'compressionMode' in previous_config:
        body = _combo_update(combo, existing, inherit_compression)
        api.request('PUT', '/api/combos/' + quote(existing['id'], safe=''), body)


def apply_combos(api, combos, connections, existing_combos, ids):
    for name, combo in combos.items():
        _apply_single_combo(api, combo, connections, existing_combos, ids)


def _direct_models(routes, providers, label, accepted_types):
    if not isinstance(routes, accepted_types) or any(
            not isinstance(model, str) or '*' in model or any(char.isspace() for char in model)
            or model.partition('/')[0] not in providers or not model.partition('/')[2]
            for model in routes):
        raise ProvisionError(f'{label} must reference explicit models of configured providers')
    return routes


def _validate_gateway_key(key, gateway_key, before):
    """Validate the gateway key against config and existing keys."""
    if key is not None and not key_matches(key, gateway_key):
        raise ProvisionError('OMNIROUTE_API_KEY does not match the managed gateway key')
    if key and (key.get('isActive') is False or key.get('revokedAt') or key.get('isBanned')):
        raise ProvisionError('Managed gateway key is inactive, revoked or banned')
    if key is None and any(key_matches(item, gateway_key) for item in before['apiKeys']):
        raise ProvisionError('Gateway secret already belongs to another named API key')


def _verify_checks(checks):
    """Verify all expected checks pass."""
    for label, actual, expected in checks:
        for field, value in expected.items():
            if not contains(actual, {field: value}):
                raise ProvisionError(f'{label} verification failed for field {field}')


def provision(api, config, combos, environ, *, eval_models=()):
    # Resolve every reference and secret before the first remote mutation.
    config = copy.deepcopy(config)
    combos = {name: resolve_combo(name, combo, config.get('comboDefaults', {}))
              for name, combo in combos.items()}
    providers = {route: item for route, item in config['providers'].items()
                 if item.get('enabled', True)}
    key_config = config['apiKey']
    password = secret(environ, 'OMNIROUTE_INITIAL_PASSWORD')
    gateway_key = secret(environ, key_config['keyEnv'])
    # Local Ollama ignores the bearer token required by the compatible-provider API.
    credentials = {provider: 'ollama' if provider == 'ollama-local' else secret(environ, item['apiKeyEnv'])
                   for provider, item in providers.items()}
    models = configured_models(providers, combos)
    models.extend(_direct_models(key_config['permissions'].get('allowedModels', []), providers, 'Direct allowedModels', list))
    models.extend(_direct_models(eval_models, providers, 'Eval models', (list, tuple)))

    api.request('POST', '/api/auth/login', {'password': password})
    # The native export is kept only in memory. It lets us match an existing
    # gateway secret exactly, including legacy keys without a stored hash.
    before = api.request('GET', '/api/settings/export-json')
    key = named(before['apiKeys'], key_config['name'])
    _validate_gateway_key(key, gateway_key, before)
    ids = resolve_provider_ids(api, before, providers)
    existing_providers = existing_connections(before, providers, credentials, ids)
    existing_combos = {name: named(before['combos'], name) for name in combos}

    apply_settings(api, before, config)
    connections = apply_connections(api, providers, credentials, existing_providers, ids)
    apply_combos(api, combos, connections, existing_combos, ids)

    if key is None:
        # Native key creation generates its own secret. Import only the supplied
        # key, initially with deny-all model access; apply its full policy below.
        key = {'id': str(uuid.uuid4()), 'name': key_config['name'], 'key': gateway_key,
               'modelAccessMode': 'restricted', 'allowedModels': [], 'noLog': False}
        api.request('POST', '/api/settings/import-json', {'apiKeys': [key]})
    permissions = {
        **key_config['permissions'], 'modelAccessMode': 'restricted',
        'allowedModels': list(dict.fromkeys(models)), 'allowedCombos': list(combos),
        'allowedConnections': list(connections.values()),
    }
    if not contains(key, permissions):
        api.request('PATCH', '/api/keys/' + quote(key['id'], safe=''), permissions)

    after = api.request('GET', '/api/settings/export-json')
    for name, combo in combos.items():
        actual = named(after['combos'], name) or {}
        if 'compressionMode' not in combo['config'] and 'compressionMode' in (actual.get('config') or {}):
            raise ProvisionError(f'combo {name} did not restore global compression inheritance')
    checks = [('settings', after['settings'], config['settings']),
              ('key permissions', named(after['apiKeys'], key_config['name']), permissions)]
    checks.extend(('combo ' + name, named(after['combos'], name), combo)
                  for name, combo in combos.items())
    by_id = {item['id']: item for item in after['providerConnections']}
    checks.extend(('provider ' + provider, by_id.get(connections[provider]), {
        'id': connections[provider], 'provider': ids[provider], 'apiKey': credentials[provider]})
        for provider in providers)
    _verify_checks(checks)
    return {'providers': len(connections), 'combos': len(combos), 'apiKeys': 1}


def gateway_eval_providers(providers, profiles):
    # A custom node mirroring an AX profile must preserve its pinned direct evals.
    return {route for route, item in providers.items() if item.get('enabled', True) and (
            'node' not in item or item['node']['baseUrl'] != profiles.get(route.replace('-', '_'), {}).get(
                'environment', {}).get('HARNESS_BASE_URL'))}


def gateway_eval_models(document, providers):
    variants = document['x-evals']['variants']
    if not isinstance(variants, list) or not variants:
        raise ProvisionError('Eval configuration must contain a nonempty x-evals.variants list')
    profiles = json.loads((ROOT / 'config/agents.json').read_text())
    gateway_routes = gateway_eval_providers(providers, profiles)
    gateway_models = []
    for variant in variants:
        model = variant['model']
        if not isinstance(model, str):
            raise ProvisionError('Eval models must be strings')
        route, _, upstream = model.partition('/')
        if not route or not upstream or '*' in model or any(c.isspace() for c in model):
            raise ProvisionError('Eval models must name an explicit provider/model')
        if route in gateway_routes:
            gateway_models.append(model)
        elif route.replace('-', '_') not in profiles:
            raise ProvisionError(f'Unknown eval provider: {route}')
    return gateway_models


def _load_config(args):
    """Load and validate configuration from command-line arguments."""
    config = json.loads(_read_config_file(args.config, "--config", ROOT))
    combos = json.loads(_read_config_file(args.combos, "--combos", ROOT))
    document = json.loads(_read_config_file(args.evals_config, "--evals-config", ROOT))
    return config, combos, gateway_eval_models(document, config['providers'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', default=os.environ.get('OMNIROUTE_URL', 'https://127.0.0.1:20128'))
    parser.add_argument('--config', type=Path, default=ROOT / 'config/omniroute/settings.json')
    parser.add_argument('--combos', type=Path, default=ROOT / 'config/omniroute/combos.json')
    parser.add_argument('--evals-config', type=Path, default=ROOT / 'evals/config.json')
    args = parser.parse_args()
    try:
        config, combos, eval_models = _load_config(args)
        result = provision(Api(args.url), config, combos, os.environ,
                           eval_models=eval_models)
    except ProvisionError as exc:
        print(f'OmniRoute provisioning failed: {exc}', file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError):
        print('OmniRoute provisioning failed: check configuration files and their schema',
              file=sys.stderr)
        return 1
    print('OmniRoute configuration verified: ' + json.dumps(result))
    return 0


if __name__ == '__main__':
    sys.exit(main())
