"""Read-only PR acceptance report. Run python -m popot_agents.pr_readiness --help."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPSConnection
import json
import os
import re
import ssl
import subprocess
import time
from urllib.parse import quote, urlencode

from popot_agents.network import READINESS_URLS, reachable
from popot_agents.pr_checks import SONAR_CRITERIA, ci_result, finding_count, guardian_check, guardian_status


CODECOV_HOST = 'api.codecov.io'


class OfflineRead(Exception):
    """Stop the complete assessment instead of reporting a stale partial result."""


def api(host, path, headers=None, body=None, *, retry=True):  # NOSONAR (S3776)
    conn = HTTPSConnection(host, timeout=15)
    try:
        conn.request('POST' if body else 'GET', path, body=json.dumps(body) if body else None,
                     headers={'User-Agent': 'popot-agents', 'Content-Type': 'application/json', **(headers or {})})
        response = conn.getresponse()
        if retry and host == CODECOV_HOST and body is None and response.status in (403, 429):
            delay = response.getheader('Retry-After')
            if delay in ('1', '2', '3', '4', '5'):
                conn.close()
                time.sleep(int(delay))
                return api(host, path, headers, retry=False)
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


def pages(endpoint, field=None, *, first_page=None):
    rows = []
    for page in range(1, 101):
        result = first_page if page == 1 and first_page is not None else github(endpoint + f'&page={page}')
        items = result[field] if field else result
        if not isinstance(items, list):
            raise ValueError('Invalid GitHub page')
        rows.extend(items)
        if len(items) < 100:
            if field and result.get('total_count', len(rows)) != len(rows):
                raise ValueError('Incomplete GitHub check results')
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
        if data.get('errors'):
            raise ValueError('Incomplete GitHub review thread results')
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


def _count(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        return int(value)
    raise ValueError('Expected a nonnegative count')


def sonar_coverage(values):
    lines, conditions, missed_lines, missed_conditions = (
        _count(values[key]) for key in ('new_lines_to_cover', 'new_conditions_to_cover',
                                        'new_uncovered_lines', 'new_uncovered_conditions'))
    if missed_lines > lines or missed_conditions > conditions:
        return None
    total = lines + conditions
    if not total:
        return {'source': 'sonar_new_code', 'lines_and_conditions': 0, 'percent': None}
    raw = values['new_coverage']
    if not isinstance(raw, str):
        return None
    percent = float(raw)
    if not 0 <= percent <= 100:
        return None
    covered = total - missed_lines - missed_conditions
    return {'source': 'sonar_new_code', 'covered': covered, 'lines_and_conditions': total,
            'percent': percent, 'uncovered_lines': missed_lines, 'uncovered_conditions': missed_conditions}


def _meets_target(value, minimum):
    if value['percent'] is None:
        return value['lines_and_conditions'] == 0
    return (value['percent'] >= minimum and
            value['covered'] * 100 >= minimum * value['lines_and_conditions'])


def coverage(repository, number, sha, scope, fallback=None):
    owner, repo = repository.split('/')
    path = f'/api/v2/github/{owner}/repos/{repo}'
    if scope == 'project':
        data = api(CODECOV_HOST, path + '/commits/' + sha)
        totals = data['totals'] if data['commitid'] == sha else {}
    else:
        try:
            data = api(CODECOV_HOST, path + f'/compare/?pullid={number}')
        except (OSError, RuntimeError):
            # Codecov can rate-limit GitHub comparisons. Sonar reports new code
            # separately, with a denominator including both lines and conditions.
            return fallback
        totals = data['totals']['patch'] if data['head_commit'] == sha else {}
    hits, lines = totals.get('hits'), totals.get('lines')
    if type(hits) is int and type(lines) is int and 0 <= hits <= lines and lines > 0:
        return {'source': 'codecov', 'covered': hits, 'lines': lines, 'percent': 100 * hits / lines}
    return None


def _sonar_revision(project, number):
    query = urlencode({'project': project})
    rows = api('sonarcloud.io', '/api/project_pull_requests/list?' + query)['pullRequests']
    return next(((row['commit']['sha'], row.get('analysisDate')) for row in rows if row['key'] == str(number)), None)


def _sonar_measures(read, project, number):
    component = read('measures/component', component=project, metricKeys=(
        'new_coverage,new_lines_to_cover,new_uncovered_lines,new_conditions_to_cover,'
        'new_uncovered_conditions,new_vulnerabilities'))['component']
    if component.get('key') != project or component.get('pullRequest') != str(number):
        raise ValueError('Unexpected Sonar PR')
    return {item['metric']: item['periods'][0]['value'] for item in component['measures']}


def _sonar_criteria(project, number, sha, minimum):
    """Bind all Sonar endpoints to one PR analysis, including concurrent rescans."""
    def read(endpoint, **params):
        query = urlencode({**params, 'pullRequest': number})
        return api('sonarcloud.io', '/api/' + endpoint + '?' + query)

    def unknown(reason):
        return {key: {'state': 'unknown', 'error': reason} for key in sorted(SONAR_CRITERIA)}

    def open_issues():
        data = read('issues/search', componentKeys=project, resolved='false', ps=1)
        return _count(data['total'])

    def hotspots():
        data = read('hotspots/search', projectKey=project, status='TO_REVIEW', ps=1)
        return _count(data['paging']['total'])

    def gate():
        status = read('qualitygates/project_status', projectKey=project)['projectStatus']['status']
        return status if status in ('OK', 'ERROR', 'WARN') else None

    if not project:
        return unknown('Sonar project key unavailable')
    try:
        analysis = _sonar_revision(project, number)
        if not analysis or analysis[0] != sha:
            return unknown('Sonar analysis does not match PR head')
        result = {
            'sonar_open_issues': criterion(open_issues, lambda n: n == 0),
            'sonar_quality_gate': criterion(gate, lambda status: status == 'OK'),
            'sonar_security_hotspots': criterion(hotspots, lambda n: n == 0),
        }
        measures = criterion(lambda: _sonar_measures(read, project, number), bool)
        if measures['state'] == 'passed':
            values = measures['value']
            result['sonar_new_vulnerabilities'] = criterion(
                lambda: _count(values['new_vulnerabilities']), lambda n: n == 0)
            result['sonar_new_coverage'] = criterion(
                lambda: sonar_coverage(values), lambda v: _meets_target(v, minimum))
        else:
            result.update(sonar_new_coverage=measures, sonar_new_vulnerabilities=measures)
        if _sonar_revision(project, number) != analysis:
            return unknown('Sonar analysis changed during assessment')
        return result
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        return unknown(type(exc).__name__)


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


def scan_alerts(root, number, revisions, head):
    ref = quote(f'refs/pull/{number}/merge', safe='')
    analyses = pages(f'{root}/code-scanning/analyses?ref={ref}&per_page=100')
    if not analyses:
        # GitHub can retain only the head ref after a PR is merged.
        ref = quote(f'refs/pull/{number}/head', safe='')
        analyses = pages(f'{root}/code-scanning/analyses?ref={ref}&per_page=100')
        revisions = {head}
    if not any(a.get('commit_sha') in revisions and not a.get('error') for a in analyses):
        return None
    alerts = set()
    for target in ('head', 'merge'):
        ref = quote(f'refs/pull/{number}/{target}', safe='')
        alerts.update(row['number'] for row in pages(f'{root}/code-scanning/alerts?state=open&ref={ref}&per_page=100'))
    return len(alerts)


def mergeability(current):
    merge_state = current.get('mergeable_state')
    state = 'not_applicable' if current['state'] == 'closed' else 'failed'
    if current['state'] == 'open':
        if merge_state == 'unknown':
            state = 'unknown'
        elif current.get('draft') is False and current.get('mergeable') is True and merge_state in {'clean', 'has_hooks'}:
            state = 'passed'
    return {'state': state, 'value': {'state': current['state'], 'merged': current.get('merged'),
                                     'draft': current.get('draft'),
                                     'mergeable_state': merge_state}}


def sonar_project_at(root, sha):
    config = github(f'{root}/contents/sonar-project.properties?ref={sha}')
    if config.get('encoding') != 'base64' or config.get('type') != 'file':
        return None
    content = base64.b64decode(config['content']).decode()
    keys = re.findall(r'(?m)^\s*sonar\.projectKey\s*=\s*([\w.:-]+)[ \t]*\r?$', content)
    return keys[0] if len(keys) == 1 else None


def _assessment_criteria(repository, number, sha, project, scope, minimum, *,
                         full_assessment, guardian, root, revisions, apps):
    """Build the optional readiness criteria around the CI verdict."""
    criteria = {}
    if guardian or full_assessment:
        criteria['gitguardian'] = criterion(lambda: security_result(guardian), lambda clean: clean is True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        threads = pool.submit(criterion, lambda: remaining_threads(repository, number), lambda n: n == 0)
        alerts = None
        if full_assessment or 'github-advanced-security' in apps:
            alerts = pool.submit(criterion, lambda: scan_alerts(root, number, revisions, sha), lambda n: n == 0)
        if full_assessment:
            criteria.update(_sonar_criteria(project, number, sha, minimum if scope == 'patch' else 0))
        codecov = 'codecov' in apps
        if scope != 'none':
            fallback = criteria.get('sonar_new_coverage', {}).get('value') if not codecov else None
            criteria['coverage_' + scope] = criterion(
                lambda: coverage(repository, number, sha, scope, fallback), lambda v: v['percent'] >= minimum)
        if codecov and scope != 'patch':
            criteria['coverage_patch'] = criterion(lambda: coverage(repository, number, sha, 'patch'), bool)
        criteria['open_review_threads'] = threads.result()
        if alerts:
            criteria['code_scanning_alerts'] = alerts.result()
    return criteria


def readiness(repository, number, project, scope, minimum, *, discover_sonar_project=False):
    root = 'repos/' + repository
    pr = f'{root}/pulls/{number}'
    initial = github(pr)
    sha = initial['head']['sha']
    runs = pages(f'{root}/commits/{sha}/check-runs?per_page=100', 'check_runs')
    if any(run.get('head_sha') != sha for run in runs):
        raise RuntimeError('Check run revision differs from PR head')
    apps = {(run.get('app') or {}).get('slug') for run in runs}
    full_assessment = bool(project or discover_sonar_project or apps & {'sonarqubecloud', 'sonarcloud'})
    if full_assessment and not project:
        project = criterion(lambda: sonar_project_at(root, sha), bool).get('value')
    guardian = [run for run in runs if guardian_check(run) and (run.get('app') or {}).get('slug') == 'gitguardian']
    endpoint = f'{root}/commits/{sha}/status?per_page=100'
    combined = github(endpoint)
    statuses = combined.get('statuses', [])
    if combined['total_count'] > 100:
        statuses = pages(endpoint, 'statuses', first_page=combined)
    if any(str(item.get('context', '')).casefold().partition('/')[0] == 'codecov' for item in statuses):
        apps.add('codecov')
    criteria = {'ci': ci_criterion(runs, guardian, combined, scope == 'none' and not full_assessment)}
    revisions = {sha, initial.get('merge_commit_sha')} - {None}
    criteria.update(_assessment_criteria(repository, number, sha, project, scope, minimum,
                                         full_assessment=full_assessment, guardian=guardian,
                                         root=root, revisions=revisions, apps=apps))
    current = github(pr)
    stable = (current['head']['sha'] == sha and initial.get('base', {}).get('sha') == current.get('base', {}).get('sha'))
    criteria['mergeable'] = mergeability(current)
    return {'repository': repository, 'pull_request': number, 'revision': sha, 'current': stable,
            'base_revision': initial.get('base', {}).get('sha'),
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
