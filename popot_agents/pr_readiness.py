"""Read-only PR acceptance report. Run python -m popot_agents.pr_readiness --help."""
import argparse
import base64
from http.client import HTTPSConnection
import json
import os
import re
import ssl
import subprocess
from urllib.parse import quote, urlencode

from popot_agents.network import READINESS_URLS, reachable
from popot_agents.pr_checks import ci_result, finding_count, guardian_check, guardian_status


class OfflineRead(Exception):
    """Stop the complete assessment instead of reporting a stale partial result."""


def api(host, path, headers=None, body=None):
    conn = HTTPSConnection(host, timeout=15)
    try:
        conn.request('POST' if body else 'GET', path, body=json.dumps(body) if body else None,
                     headers={'User-Agent': 'popot-agents', 'Content-Type': 'application/json', **(headers or {})})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f'{host}: HTTP {response.status}')
        return json.loads(response.read())
    except OSError as exc:
        if os.getenv('AX_NETWORK_WAIT') == '1' and not isinstance(exc, ssl.SSLError):
            for name, url in READINESS_URLS.items():
                if url == 'https://' + host and not reachable(url):
                    raise OfflineRead(name) from None
        raise
    finally:
        conn.close()


def github(endpoint, body=None):
    token = os.getenv('GH_TOKEN')
    if not token:
        local = subprocess.run(['gh', 'auth', 'token', '--hostname', 'github.com'],
                               capture_output=True, text=True, timeout=10, check=True)
        token = local.stdout.strip()
    return api('api.github.com', '/' + endpoint, {'Authorization': 'Bearer ' + token}, body)


def pages(endpoint, field=None):
    rows = []
    for page in range(1, 101):
        result = github(endpoint + f'&page={page}')
        items = result[field] if field else result
        if not isinstance(items, list):
            raise ValueError('Invalid GitHub page')
        rows.extend(items)
        if len(items) < 100:
            return rows
    raise RuntimeError('Incomplete GitHub pagination')


def remaining_threads(repository, number):
    owner, repo = repository.split('/')
    query = """query($owner:String!,$repo:String!,$n:Int!,$after:String) {
      repository(owner:$owner,name:$repo){pullRequest(number:$n){reviewThreads(first:100,after:$after){
        nodes{isResolved} pageInfo{hasNextPage endCursor}}}}}"""
    variables = {'owner': owner, 'repo': repo, 'n': number, 'after': None}
    total = 0
    while True:
        data = github('graphql', {'query': query, 'variables': variables})
        threads = data['data']['repository']['pullRequest']['reviewThreads']
        total += sum(node['isResolved'] is not True for node in threads['nodes'])
        if not threads['pageInfo']['hasNextPage']:
            return total
        cursor = threads['pageInfo']['endCursor']
        if not cursor or cursor == variables['after']:
            raise ValueError('Incomplete review thread pagination')
        variables['after'] = cursor


def incident_resolved(incident_id, token):
    incident = api('api.gitguardian.com', '/v1/incidents/secrets/' + incident_id,
                   {'Authorization': 'Token ' + token})
    if str(incident.get('id')) != incident_id:
        return None
    return (incident['status'] == 'RESOLVED' or
            incident['status'] == 'IGNORED' and incident.get('ignore_reason') == 'false_positive')


def all_clean(results):
    if False in results:
        return False
    return True if results and None not in results else None


def guardian_run_result(run):
    status = guardian_status(run)
    if status == 'passed':
        return True
    count = finding_count(run)
    output = run.get('output') or {}
    ids = set(re.findall(r'https://dashboard\.gitguardian\.com/workspace/\d+/incidents/(\d+)\b',
                         output.get('text') or ''))
    token = os.getenv('GITGUARDIAN_API_KEY')
    if not (count and token and len(ids) == count):
        return False if status == 'failed' else None
    return all_clean([incident_resolved(incident_id, token) for incident_id in ids])


def security_result(runs):
    return all_clean([guardian_run_result(run) for run in runs])


def sonar_coverage(project, number, sha):
    if not project:
        return None
    measures = sonar_read(project, number, sha, '/api/measures/component?', {
        'component': project, 'pullRequest': number, 'metricKeys':
        'new_lines_to_cover,new_uncovered_lines,new_conditions_to_cover,new_uncovered_conditions'})
    if not measures:
        return None
    values = {m['metric']: int(m['periods'][0]['value']) for m in measures['component']['measures']}
    lines = values['new_lines_to_cover'] + values['new_conditions_to_cover']
    missed = values['new_uncovered_lines'] + values['new_uncovered_conditions']
    if 0 <= missed <= lines and lines > 0:
        return {'source': 'sonar_new_code', 'covered': lines - missed, 'lines_and_conditions': lines,
                'percent': (lines - missed) * 100 / lines}
    return None


def coverage(repository, number, sha, scope, project):
    owner, repo = repository.split('/')
    path = f'/api/v2/github/{owner}/repos/{repo}'
    if scope == 'project':
        data = api('api.codecov.io', path + '/commits/' + sha)
        totals = data['totals'] if data['commitid'] == sha else {}
    else:
        try:
            data = api('api.codecov.io', path + f'/compare/?pullid={number}')
        except (OSError, RuntimeError):
            # Codecov can rate-limit GitHub comparisons. Sonar reports new code
            # separately, with a denominator including both lines and conditions.
            return sonar_coverage(project, number, sha)
        totals = data['totals']['patch'] if data['head_commit'] == sha else {}
    hits, lines = totals.get('hits'), totals.get('lines')
    if type(hits) is int and type(lines) is int and 0 <= hits <= lines and lines > 0:
        return {'source': 'codecov', 'covered': hits, 'lines': lines, 'percent': 100 * hits / lines}
    return None


def sonar_read(project, number, sha, endpoint, params):
    query = urlencode({'project': project})
    def revision():
        rows = api('sonarcloud.io', '/api/project_pull_requests/list?' + query)['pullRequests']
        return next((r.get('commit', {}).get('sha') for r in rows if r.get('key') == str(number)), None)
    if revision() != sha:
        return None
    data = api('sonarcloud.io', endpoint + urlencode(params))
    return data if revision() == sha else None


def sonar_issues(project, number, sha):
    data = sonar_read(project, number, sha, '/api/issues/search?', {
        'componentKeys': project, 'pullRequest': number, 'resolved': 'false', 'ps': 1})
    return data['total'] if data else None


def criterion(read, passes):
    try:
        value = read()
        if value is None:
            return {'state': 'unknown', 'value': None}
        return {'state': 'passed' if passes(value) else 'failed', 'value': value}
    except (OSError, ValueError, RuntimeError, KeyError, IndexError, TypeError) as exc:
        return {'state': 'unknown', 'error': type(exc).__name__}


def ci_criterion(runs, guardian, combined, basic):
    ci, detail = ci_result([r for r in runs if r not in guardian])
    if not runs and combined.get('state') == 'success' and combined['total_count']:
        ci, detail = 'passed', 'GitHub commit statuses passed'
    if combined['total_count']:
        legacy = combined['state']
        if legacy in {'error', 'failure'}:
            ci, detail = 'failed', 'A GitHub commit status failed'
        elif legacy != 'success' and ci != 'failed':
            ci, detail = 'observed', 'A GitHub commit status is pending'

    if not runs and not combined['total_count'] and basic:
        return {'state': 'not_configured', 'value': 'No GitHub checks or statuses were reported'}
    return {'state': 'unknown' if ci == 'observed' else ci, 'value': detail}


def scan_alerts(root, number, revisions):
    ref = quote(f'refs/pull/{number}/merge', safe='')
    analyses = pages(f'{root}/code-scanning/analyses?ref={ref}&per_page=100')
    if not any(a.get('commit_sha') in revisions and not a.get('error') for a in analyses):
        return None
    return len(pages(f'{root}/code-scanning/alerts?state=open&ref={ref}&per_page=100'))


def mergeability(current):
    merge_state = current.get('mergeable_state')
    state = 'failed'
    if current['state'] == 'open':
        if merge_state == 'unknown':
            state = 'unknown'
        elif current.get('draft') is False and current.get('mergeable') is True and merge_state in {'clean', 'has_hooks'}:
            state = 'passed'
    return {'state': state, 'value': {'state': current['state'], 'draft': current.get('draft'),
                                     'mergeable_state': merge_state}}


def sonar_project_at(root, sha):
    config = github(f'{root}/contents/sonar-project.properties?ref={sha}')
    if config.get('encoding') != 'base64' or config.get('type') != 'file':
        return None
    content = base64.b64decode(config['content']).decode()
    keys = re.findall(r'(?m)^\s*sonar\.projectKey\s*=\s*([\w.:-]+)[ \t]*\r?$', content)
    return keys[0] if len(keys) == 1 else None


def _assessment_criteria(repository, number, sha, project, scope, minimum, *,
                         full_assessment, guardian, root, revisions):
    """Build the optional readiness criteria around the CI verdict."""
    criteria = {}
    if guardian or full_assessment:
        criteria['gitguardian'] = criterion(lambda: security_result(guardian), lambda clean: clean is True)
    if scope != 'none':
        criteria['coverage_' + scope] = criterion(
            lambda: coverage(repository, number, sha, scope, project), lambda v: v['percent'] >= minimum)
    if full_assessment:
        criteria['sonar_open_issues'] = (criterion(lambda: sonar_issues(project, number, sha), lambda n: n == 0)
                                         if project else {'state': 'unknown', 'error': 'Sonar project key unavailable'})
    criteria['open_review_threads'] = criterion(lambda: remaining_threads(repository, number), lambda n: n == 0)
    if full_assessment:
        criteria['code_scanning_alerts'] = criterion(lambda: scan_alerts(root, number, revisions), lambda n: n == 0)
    return criteria


def readiness(repository, number, project, scope, minimum, *, discover_sonar_project=False):
    root = 'repos/' + repository
    pr = f'{root}/pulls/{number}'
    initial = github(pr)
    sha = initial['head']['sha']
    full_assessment = bool(project) or discover_sonar_project
    if discover_sonar_project and not project:
        project = criterion(lambda: sonar_project_at(root, sha), bool).get('value')
    runs = pages(f'{root}/commits/{sha}/check-runs?per_page=100', 'check_runs')
    if any(run.get('head_sha') != sha for run in runs):
        raise RuntimeError('Check run revision differs from PR head')
    guardian = [run for run in runs if guardian_check(run) and (run.get('app') or {}).get('slug') == 'gitguardian']
    combined = github(f'{root}/commits/{sha}/status?per_page=100')
    criteria = {'ci': ci_criterion(runs, guardian, combined, scope == 'none' and not full_assessment)}
    revisions = {sha, initial.get('merge_commit_sha')} - {None}
    criteria.update(_assessment_criteria(repository, number, sha, project, scope, minimum,
                                         full_assessment=full_assessment, guardian=guardian,
                                         root=root, revisions=revisions))
    current = github(pr)
    stable = (current['head']['sha'] == sha and initial.get('base', {}).get('sha') == current.get('base', {}).get('sha'))
    criteria['mergeable'] = mergeability(current)
    return {'repository': repository, 'pull_request': number, 'revision': sha, 'current': stable,
            'minimum_coverage': minimum, 'criteria': criteria,
            'ready': stable and all(item['state'] in {'passed', 'not_configured'} for item in criteria.values())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repository')
    parser.add_argument('number', type=int)
    parser.add_argument('--sonar-project', default='')
    parser.add_argument('--discover-sonar-project', action='store_true')
    parser.add_argument('--coverage-scope', required=True, choices=['none', 'patch', 'project'])
    parser.add_argument('--minimum-coverage', type=float, default=100)
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*', args.repository) or args.number <= 0 or not 0 <= args.minimum_coverage <= 100:
        parser.error('Invalid repository, PR number or coverage threshold')
    try:
        report = readiness(args.repository, args.number, args.sonar_project, args.coverage_scope, args.minimum_coverage,
                           discover_sonar_project=args.discover_sonar_project)
    except OfflineRead as exc:
        print(json.dumps({'offline': exc.args[0]}))
        return 3
    print(json.dumps(report, indent=2))
    return 0 if report['ready'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
