"""Publish post-hoc Phoenix evidence summaries through existing OTLP monitoring."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import time

from evals import exclusive, save
from evals.metrics import _post, payload
from evals.trace_analysis import digest


def capture_experiment(directory, endpoint, key):
    """Read back one completed import; never publish a partially ingested experiment."""
    from evals.runtime import API, build_report, evaluator_fingerprint, fetch_spans, project_id, render
    from evals.phoenix import identifier

    source = json.loads((directory / 'report.json').read_text())
    journal = json.loads((directory / 'phoenix.json').read_text())
    if (not source.get('finished_at') or not source.get('planned_runs')
            or len(source['results']) != source['planned_runs']
            or len(journal['runs']) != source['planned_runs']
            or not all(r.get('evaluations_complete') for r in journal['runs'].values())):
        raise RuntimeError('Only completed eval experiments can publish trace analysis')
    output = directory / 'trace-analysis'
    with exclusive(directory / '.trace-analysis.lock'):
        snapshot_path = output / 'snapshot.json'
        if snapshot_path.exists():
            snapshot = json.loads(snapshot_path.read_text())
            if snapshot['provenance'].get('experiment_id') != journal['experiment_id']:
                raise ValueError('Saved trace analysis belongs to another experiment')
        else:
            api = API(endpoint, key)
            project = journal['project_name']
            snapshot = {'provenance': {'endpoint': endpoint, 'project': project,
                'project_id': project_id(api, project), 'experiment_id': journal['experiment_id'],
                'experiment_name': journal.get('display_name', journal['experiment_id']),
                'start_time': source['started_at'], 'end_time': source['finished_at'],
                'captured_at': datetime.now(timezone.utc).isoformat(), 'evaluator_sha256': evaluator_fingerprint()},
                # The completed experiment owns this full window. Expanding every
                # root session would load its payload a second time into memory.
                'spans': fetch_spans(api, project, source['started_at'], source['finished_at'])}
        counts = Counter(s['context']['trace_id'] for s in snapshot['spans'])
        expected = {}
        for row in source['results']:
            receipt = journal['runs'][row['case_id'] + '/' + str(row['repetition'])]
            per_trace = receipt.get('trace_spans')
            if per_trace is None:
                # Legacy journals counted the independent judge in the run's total.
                per_trace = {receipt['trace_id']: receipt['spans']}
                judge = row.get('judge', {})
                if judge.get('started_at_ns') and judge.get('finished_at_ns'):
                    per_trace[receipt['trace_id']] -= 1
                    per_trace[identifier(journal['experiment_id'] + '/' + row['case_id'] + '/' +
                                         str(row['repetition']) + '/judge', 32)] = 1
            expected.update(per_trace)
        if any(counts[trace] < count for trace, count in expected.items()):
            raise RuntimeError('Phoenix import is not fully readable; retry publication of the saved measurements')
        output.mkdir(mode=0o700, exist_ok=True)
        output.chmod(0o700)
        if not snapshot_path.exists():
            save(snapshot_path, snapshot)
            snapshot_path.chmod(0o600)
        provenance = {**snapshot['provenance'], 'analysis_evaluator_sha256': evaluator_fingerprint(),
                      'snapshot_sha256': hashlib.sha256(snapshot_path.read_bytes()).hexdigest()}
        report = build_report(snapshot['spans'], provenance)
        save(output / 'report.json', report)
        (output / 'summary.md').write_text(render(report))
        return output / 'report.json'


def _usage_metrics(usage):
    if not usage:
        return {}
    values = {key: usage[key] for key in ('unknown_token_requests', 'unpriced_requests', 'requests')}
    for metric, missing in [('tokens_known', 'unknown_token_requests'), ('cost_usd_known', 'unpriced_requests')]:
        if usage[missing] < usage['requests']:
            values[metric] = usage[metric]
    return values


def publish(report):
    provenance = report['provenance']
    analysis = digest({'snapshot': provenance.get('snapshot_sha256', digest(provenance)),
                       'policy': report['trace_analysis']['policy_sha256'],
                       'reference': report['trace_analysis'].get('reference_sha256')})[:16]
    policy = report['trace_analysis']['policy_sha256'][:12]
    body = payload({}, {}, kind='trace_workflow')
    output = body['resourceMetrics'][0]['scopeMetrics'][0]['metrics']
    output.clear()

    def add(labels, values, kind):
        output.extend(payload(labels, values, kind=kind)['resourceMetrics'][0]['scopeMetrics'][0]['metrics'])

    cohorts = {workflow: cohort['id'] for cohort in report['cohorts'] for workflow in cohort['workflow_ids']}
    captured = str(provenance.get('captured_at', ''))[:19].replace('T', ' ')
    models = sorted({model for row in report['workflows'] for model in row['models']})
    experiment = provenance.get('experiment_name') or ', '.join(models) or 'unknown'
    analysis_label = f'{experiment} · {captured or "без даты"} · {analysis[:6]}'
    group = lambda row: (tuple(row['case_ids']), tuple(row['models']))
    totals = Counter(group(row) for row in report['workflows'])
    numbers = Counter()
    for row in sorted(report['workflows'], key=lambda row: row['id']):
        case = ', '.join(row['case_ids']) or 'runtime'
        key = group(row)
        numbers[key] += 1
        labels = {'analysis': analysis, 'project': str(provenance.get('project', 'unknown')),
                  'workflow': row['id'], 'model': ', '.join(row['models']) or 'unknown',
                  'policy_hash': policy}
        usage = row.get('usage') or {}
        for entry in usage.get('by_role_model', []):
            add({**labels, 'role': entry['role'], 'agent_model': entry['model']},
                _usage_metrics(entry), 'trace_usage')
        add(labels, {**row['metrics'], **_usage_metrics(usage), 'quality': row['quality'],
                     'false_completion': int(row['false_completion']) if row['false_completion'] is not None else None,
                     'score_lower': row['lower'], 'score_upper': row['upper'],
                     'telemetry_complete': int(row['telemetry_complete'])}, 'trace_workflow')
        add({**labels, 'case': case, 'task_label': f'{case} · запуск {numbers[key]} из {totals[key]}',
             'analysis_label': analysis_label, 'cohort': cohorts[row['id']],
             'result': 'unknown' if row['quality'] is None else 'passed' if row['quality'] == 1 else 'failed',
             'rating': f'{row["lower"]:.2f}–{row["upper"]:.2f}',
             'status': row['recommendation'], 'summary': ' '.join(row['explanation'])[:1800],
             'phoenix_url': row['phoenix_url'], 'evidence': ','.join(row['evidence_span_ids']),
             'root_session': str(row['root_session_id'] or 'unknown')},
            {'updated_at_seconds': time.time()}, 'trace_info')
    for cohort in report['cohorts']:
        labels = {'analysis': analysis, 'project': str(provenance.get('project', 'unknown')),
                  'cohort': cohort['id'], 'model': ', '.join(cohort['models']) or 'unknown', 'policy_hash': policy}
        ci = cohort['success_ci'] or {}
        add(labels, {'trials': cohort['trials'], 'verified_trials': cohort['verified_trials'],
                     'success_rate': cohort['success_rate'], 'success_ci_lower': ci.get('lower'),
                     'success_ci_upper': ci.get('upper'), 'pass_2': cohort['pass_k'].get('2')}, 'trace_cohort')
    for comparison in report['comparisons']:
        add({'analysis': analysis, 'workflow': comparison['workflow_id'], 'policy_hash': policy},
            {**comparison['improvements'], 'comparable': int(comparison['comparable'])}, 'trace_improvement')
    try:
        if any(m['gauge']['dataPoints'] for m in output):
            _post(body)
        return {'ok': True, 'analysis': analysis, 'workflows': len(report['workflows'])}
    except (OSError, ValueError, RuntimeError) as exc:
        return {'ok': False, 'error_type': type(exc).__name__, 'analysis': analysis}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('report', type=Path, nargs='?')
    source.add_argument('--capture-experiment', type=Path, help='Read back a completed Phoenix import without the SDK')
    parser.add_argument('--endpoint', default='http://127.0.0.1:6006')
    parser.add_argument('--api-key-env', default='PHOENIX_API_KEY')
    args = parser.parse_args()
    if args.capture_experiment:
        key = os.environ.get(args.api_key_env)
        if not key:
            parser.error(f'Set {args.api_key_env}; do not put tokens in command arguments')
        report = capture_experiment(args.capture_experiment, args.endpoint, key)
        print(json.dumps({'report': str(report)}))
        return
    receipt = publish(json.loads(args.report.read_text()))
    save(args.report.with_name('monitoring.json'), receipt)
    print(json.dumps(receipt))
    raise SystemExit(0 if receipt['ok'] else 1)


if __name__ == '__main__':
    main()
