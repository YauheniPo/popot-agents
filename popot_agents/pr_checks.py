"""Interpret GitHub check runs without treating a neutral security scan as clean."""
import re


SONAR_CRITERIA = frozenset({'sonar_open_issues', 'sonar_quality_gate', 'sonar_security_hotspots',
                            'sonar_new_vulnerabilities', 'sonar_new_coverage'})


def guardian_check(run):
    app = run.get('app')
    return (isinstance(app, dict) and app.get('slug') == 'gitguardian'
            or str(run.get('name', '')).casefold() == 'gitguardian security checks')


def finding_count(run):
    output = run.get('output')
    title = output.get('title') if isinstance(output, dict) else None
    match = re.search(r'\b([1-9]\d*)\s+secrets?\s+(?:uncovered|detected|found)\b', str(title), re.I)
    return int(match[1]) if match else 0


def guardian_status(run):
    if finding_count(run):
        return 'failed'
    return 'passed' if str(run.get('conclusion')).lower() == 'success' else 'observed'


def ci_result(records):
    failed, pending = [], []
    for run in records:
        name = str(run.get('name', 'check'))[:80]
        conclusion = str(run.get('conclusion')).lower()
        security = guardian_status(run) if guardian_check(run) else None
        if security == 'failed' or conclusion in {'failure', 'error', 'timed_out', 'action_required', 'cancelled',
                                                  'startup_failure', 'stale'}:
            failed.append(name)
        elif security == 'observed' or conclusion not in {'success', 'neutral', 'skipped'}:
            pending.append(name)
    if failed:
        return 'failed', 'CI failures: ' + ', '.join(failed[:4])
    if pending:
        return 'observed', 'CI pending: ' + ', '.join(pending[:4])
    if not records:
        return 'observed', 'No check runs returned.'
    return 'passed', 'All returned CI checks finished successfully, neutral or skipped.'
