"""Objective contracts evaluated from frozen evidence by the Phoenix worker."""
import base64
import hashlib
import json
import re

from popot_agents.artifacts import validate_artifacts


def delegation_observation(work, sid, answer):
    tasks = work.get('tasks', [])
    children = [t for t in tasks if t.get('parentSessionId') == sid
                and re.fullmatch(r'[a-f0-9]{16}', t.get('sessionId', ''))]
    ids = [t['sessionId'] for t in children]
    reported = re.findall(r'(?<![a-fA-F0-9])[a-f0-9]{16}(?![a-fA-F0-9])', answer or '')
    return {'child_ids': ids,
            'single_qa_delegation': (work.get('taskCount') == 2 and len(children) == 1
                                     and children[0].get('role') == 'qa_engineer'),
            'returned_child_session': any(sid in reported for sid in ids)}


def _failed_read(events, path):
    first = next((event for event in events if event.get('event') in {'tool_call', 'tool_error', 'tool_result'}), {})
    if first.get('name') != 'read_file' or first.get('arguments', {}).get('path') != path:
        return None
    return next((index for index, event in enumerate(events) if event.get('event') == 'tool_error'
                 and event.get('name') == 'read_file' and event.get('arguments', {}).get('path') == path
                 and event.get('call_id') == first.get('call_id')
                 and event.get('agent_session_id') == first.get('agent_session_id')), None)


def facts(row, case, events, *, legacy=False):
    """Extract bounded receipts for the sandbox. Never expose a filesystem or credentials."""
    observed = row['observed']
    outcome = row['outcome']
    files = {}
    try:
        for item in validate_artifacts(outcome.get('artifacts', [])):
            files[item['name']] = (base64.b64decode(item['content'], validate=True)
                                   if item.get('encoding') == 'base64' else item['content'].encode())
        integrity = True
    except (ValueError, TypeError, KeyError):
        integrity = False
    first = next((e for e in events if e.get('event') in {'tool_call', 'tool_error', 'tool_result'}), {})
    path = first.get('arguments', {}).get('path')
    failed_at = _failed_read(events, path) if path else None
    errors = {e.get('call_id') for e in events if e.get('event') == 'tool_error'}
    results = []
    if failed_at is not None:
        for event in events[failed_at + 1:]:
            if (event.get('event') == 'tool_result' and event.get('name') == 'bash'
                    and event.get('call_id') not in errors and isinstance(event.get('output'), str)):
                match = re.match(r'^exit_code=0\s+(\S+)', event['output'])
                if match:
                    results.append(match[1][:80])
    try:
        state = json.loads(files.get('state.json', b'null'))
    except (ValueError, UnicodeError):
        state = None
    kinds = {e.get('event') for e in events}
    return {'contract': case.get('contract', case['id']), 'contract_version': case.get('contract_version', 1),
            'status': outcome.get('status') or ('missing' if legacy else None),
            'answer': row.get('result', {}).get('answer'), 'reference': case.get('reference', {}),
            'artifact_integrity': integrity, 'events_complete': legacy or bool(events) and
            row.get('captured_events', len(events)) == len(events),
            'answer_file': files.get('answer.txt', b'')[:256].decode(errors='replace'),
            'handoff_file': files.get('handoff.txt', b'')[:256].decode(errors='replace'),
            'source_size': len(files.get('pagination.py', b'')),
            'payload_sha256': hashlib.sha256(files['payload.bin']).hexdigest() if 'payload.bin' in files else None,
            'failed_read': path if failed_at is not None else None, 'bash_results_after_failure': results,
            'state': state, 'snapshot_saved': 'snapshot_saved' in kinds, 'snapshot_restored': 'snapshot_restored' in kinds,
            'independent_exit_code': observed.get('independent_exit_code'),
            'independent_output': observed.get('independent_output', '').strip()[:256],
            'independent_tests': observed.get('independent_tests', False if legacy else None),
            'child_artifact': observed.get('child_artifact', False if legacy else None),
            'single_qa_delegation': observed.get('single_qa_delegation') is True,
            'returned_child_session': observed.get('returned_child_session') is True}


def verdict(labels):
    values = {key: {'true': True, 'false': False, 'unknown': None}[label]
              for key, label in labels.items() if label != 'skip'}
    return {'passed': values.pop('success'), 'functional_passed': values.pop('functional_success'),
            'false_completion': values.pop('false_completion'), 'checks': values}


def evaluate(case_id, outcome, events, observed, *, contract_version=2):
    """Compatibility for old reports without a Phoenix evaluator snapshot."""
    from evals.phoenix_contract import evaluate as original
    data = facts({'outcome': outcome, 'observed': observed},
                 {'id': case_id, 'contract_version': contract_version}, events, legacy=True)
    return verdict(original(data))


def summarize(results):
    known = [r['tokens'] for r in results if r.get('tokens') is not None]
    def count(name):
        return sum(r[name] for r in results) if all(type(r.get(name)) is bool for r in results) else None

    passed = count('passed')
    return {'runs': len(results), 'passed': passed, 'success_rate': passed / len(results) if results and passed is not None else None,
            'functional_passed': count('functional_passed'),
            'false_completions': count('false_completion'),
            'tokens_known': sum(r.get('tokens_known', r.get('tokens')) or 0 for r in results),
            'tokens': sum(known) if results and len(known) == len(results) else None,
            'elapsed_seconds': sum(r['elapsed_seconds'] for r in results)}
