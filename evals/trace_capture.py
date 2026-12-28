"""Verify the completed Phoenix import and save its trace analysis."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path

from evals import exclusive, save


def capture_experiment(directory, endpoint, key):
    """Read back one completed import; only analyze a complete set of traces."""
    from evals.runtime import API, build_report, evaluator_fingerprint, fetch_spans, project_id, render
    from evals.phoenix import identifier

    source = json.loads((directory / 'report.json').read_text())
    journal = json.loads((directory / 'phoenix.json').read_text())
    if (not source.get('finished_at') or not source.get('planned_runs')
            or len(source['results']) != source['planned_runs']
            or len(journal['runs']) != source['planned_runs']
            or not all(r.get('evaluations_complete') for r in journal['runs'].values())):
        raise RuntimeError('Trace analysis requires a completed eval experiment')
    output = directory / 'trace-analysis'
    with exclusive(directory / '.trace-analysis.lock'):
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
                'start_time': source['started_at'], 'end_time': source.get('evaluated_at', source['finished_at']),
                'captured_at': datetime.now(timezone.utc).isoformat(), 'evaluator_sha256': evaluator_fingerprint()},
                # Concurrent experiments can overlap in time, including regrades.
                'spans': [s for s in fetch_spans(api, project, trace_ids=sorted(expected))
                          if s['context']['trace_id'] in expected]}
        counts = Counter(s['context']['trace_id'] for s in snapshot['spans'])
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--capture-experiment', required=True, type=Path, help='Read back a completed Phoenix import without the SDK')
    parser.add_argument('--endpoint', default='http://127.0.0.1:6006')
    parser.add_argument('--api-key-env', default='PHOENIX_API_KEY')
    args = parser.parse_args()
    key = os.environ.get(args.api_key_env)
    if not key:
        parser.error(f'Set {args.api_key_env}; do not put tokens in command arguments')
    report = capture_experiment(args.capture_experiment, args.endpoint, key)
    print(json.dumps({'report': str(report)}))


if __name__ == '__main__':
    main()
