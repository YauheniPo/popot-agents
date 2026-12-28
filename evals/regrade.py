"""Re-evaluate saved outputs with the current judge in a separate experiment copy."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil

from evals import save, scoring
from evals.metrics import measure, tool_metrics
from evals.report import grade_trial, prepare


def regrade(source, output, *, api, route=None, evaluator=None, objective=None):
    config = json.loads((source / 'config.json').read_text())
    report = json.loads((source / 'report.json').read_text())
    if not report.get('finished_at'):
        raise ValueError('Regrade only a finished capture')
    if not (output == Path('/eval-run') and not any(output.iterdir())):
        output.mkdir(parents=True, mode=0o700, exist_ok=False)
    config.pop('trace_namespace', None)
    config.pop('monitoring_enabled', None)
    report.pop('monitoring', None)
    config['experiment_name'] = config['experiment_name'] + '-judge-v2'
    config['evaluation'] = {'version': scoring.VERSION,
        'source_report_sha256': hashlib.sha256((source / 'report.json').read_bytes()).hexdigest(),
        'source_config_sha256': hashlib.sha256((source / 'config.json').read_bytes()).hexdigest(),
        'source_experiment': json.loads((source / 'phoenix.json').read_text()) if (source / 'phoenix.json').exists() else None,
        'self_assessment': 'Preserved from the original execution; not re-created by this judge'}
    judge = prepare(output, config, api, route=route, evaluator=evaluator, objective=objective)
    if (source / 'gateway.json').is_file():
        shutil.copyfile(source / 'gateway.json', output / 'gateway.json')
    model_spans = source / 'model-spans.jsonl'
    if model_spans.is_file():
        destination = output / model_spans.name
        destination.touch(mode=0o600, exist_ok=False)
        shutil.copyfile(model_spans, destination)
    rows, report['results'] = report['results'], []
    report['source_finished_at'] = report.pop('finished_at')
    report.setdefault('planned_runs', len(rows))
    report['regraded_at'] = datetime.now(timezone.utc).isoformat()
    save(output / 'report.json', report)
    with judge.http:
        return _grade(rows, report, config, judge, source, output)


def _grade(rows, report, config, judge, source, output):
    for row in rows:
        trace = Path(row['trace_file'])
        if trace.name != row['trace_file']:
            raise ValueError('Trace must be a local capture filename')
        shutil.copyfile(source / trace, output / trace)
        case = next(c for c in config['cases'] if c['id'] == row['case_id'])
        events = [json.loads(line) for line in (output / trace).read_text().splitlines()]
        row.pop('judge', None)
        row.pop('evidence', None)
        if judge.config.get('objective'):
            from evals.evaluation import objective
            objective(row, case, events, code=judge.config['objective'])
            if 'metrics' in row:
                updated = measure(row, events)
                for key in ('objective_score', 'functional_success', 'false_completion'):
                    row['metrics'][key] = updated[key]
        grade_trial(output, config, judge, row, case, events)
        if 'metrics' not in row:
            row['metrics'] = measure(row, events)
        else:
            row['metrics'].update(tool_metrics(row, events))
        row['metrics'].update(judge_score=row['judge']['score'], judge_tokens=row['judge']['tokens'])
        report['results'].append(row)
        save(output / (trace.stem + '.json'), row)
        save(output / 'report.json', report)
        print('REGRADED', row['case_id'], row['repetition'], row['judge'].get('status'), flush=True)
    report['finished_at'] = datetime.now(timezone.utc).isoformat()
    if judge.config.get('objective'):
        from evals.contracts import summarize
        report['summary'] = {**report.get('summary', {}), **summarize(report['results'])}
    report['evaluated_at'] = report['finished_at']
    save(output / 'report.json', report)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--judge', default=scoring.settings()['judge']['model'])
    parser.add_argument('--evaluator', default=scoring.settings()['judge']['evaluator'])
    parser.add_argument('--objective')
    parser.add_argument('--api-key-env', default='PHOENIX_ADMIN_SECRET')
    parser.add_argument('--endpoint', default='http://phoenix:6006')
    args = parser.parse_args()
    if os.getenv('POPOT_PHOENIX_WORKER') == '1':
        from evals.runtime import API
        regrade(args.source, args.output, api=API(args.endpoint, os.environ[args.api_key_env]),
                route=args.judge, evaluator=args.evaluator, objective=args.objective)
    else:
        from evals.worker import launch
        options = ['/source', '--judge', args.judge, '--evaluator', args.evaluator]
        if args.objective:
            options += ['--objective', args.objective]
        launch('evals.regrade', args.output, options,
               inputs={args.source: '/source'}, api_key_env=args.api_key_env)
