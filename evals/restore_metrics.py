"""Restore saved eval gauges after deployment without running models or changing reports."""
import argparse
import json
from pathlib import Path

from evals.compare import compare
from evals.metrics import publish_comparisons, publish_gauges, publish_report
from evals.rating import publish as publish_rating
from evals.trace_metrics import publish as publish_trace


def read(path):
    return json.loads(path.read_text())


def checked(receipt, path):
    if not receipt['ok']:
        raise RuntimeError(f'Failed to restore eval metrics from {path}')


def restore_prometheus(samples):
    """Restore current dashboard observations from Prometheus without host reports."""
    groups = {}
    transport = {'job', 'instance', 'pod', 'namespace', 'exported_job', 'otel_scope_name'}
    for sample in samples:
        identity = {k: v for k, v in sample['metric'].items() if k not in transport}
        kind = identity.pop('__name__').removeprefix('popot_eval_')
        metric = identity.pop('metric')
        values = groups.setdefault((kind, tuple(sorted(identity.items()))), {})
        value = float(sample['value'][1])
        # Match dashboard deduplication of retained and legacy scrape routes.
        values[metric] = max(values.get(metric, value), value)
    gauges = ({'kind': kind, 'labels': dict(identity), 'values': values}
              for (kind, identity), values in groups.items())
    checked(publish_gauges(gauges), 'Prometheus')
    return {'series': sum(len(values) for values in groups.values())}


def restore(directory):
    directory = Path(directory)
    counts = dict.fromkeys(('experiments', 'comparisons', 'ratings', 'traces'), 0)
    completed = {}
    for path in sorted(directory.rglob('report.json')):
        report = read(path)
        if 'trace_analysis' in report:
            # Unpublished analysis/validation drafts are not dashboard history.
            if path.with_name('monitoring.json').is_file():
                checked(publish_trace(report), path)
                counts['traces'] += 1
            continue
        config_path = path.with_name('config.json')
        if (not config_path.is_file() or not report.get('finished_at')
                or not report.get('planned_runs') or len(report['results']) != report['planned_runs']):
            continue
        config = read(config_path)
        journal = path.with_name('phoenix.json')
        phoenix = read(journal) if journal.is_file() else {}
        checked(publish_report(report, config, phoenix_url=phoenix.get('url', ''),
                               display_name=phoenix.get('display_name', ''),
                               series_display_name=phoenix.get('series_display_name', '')), path)
        counts['experiments'] += 1
        completed.setdefault(config.get('suite_sha256'), []).append({'config': config, 'report': report})
        rating = path.with_name('rating.json')
        if rating.is_file():
            checked(publish_rating(read(rating), config, phoenix_url=phoenix.get('url', '')), rating)
            counts['ratings'] += 1
    # Any completed capture can be selected as baseline, including a different matrix.
    # compare() guards trial identities, memory mode, model pin and missing measurements.
    comparisons = ((compare(baseline, candidate), baseline['config'], candidate['config'])
                   for group in completed.values() for baseline in group for candidate in group)
    checked(publish_comparisons(comparisons), directory)
    counts['comparisons'] = sum(len(group) ** 2 for group in completed.values())
    return counts


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    print(json.dumps(restore(parser.parse_args().directory)))
