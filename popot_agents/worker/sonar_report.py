"""Retain the latest Sonar issue search across a blocked child handoff."""
import hashlib
import json

from popot_agents.runtime_config import RUNTIME
from popot_agents.telemetry import safe_value


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True)


def _page_info(data, arguments):
    paging = data.get('paging') or {}
    if not isinstance(paging, dict):
        return None
    page = paging.get('pageIndex', arguments.get('p', 1))
    size = paging.get('pageSize', arguments.get('ps'))
    total = paging.get('total', data.get('total'))
    if type(total) is not int or total < 0 or any(type(n) is not int or n < 1 for n in (page, size)):
        return None
    return page, size, total


def _issue_row(issue):
    if not isinstance(issue, dict) or not isinstance(issue.get('key'), str) or not issue['key']:
        return None
    row = {k: issue[k] for k in ('key', 'rule', 'component', 'line', 'message', 'type', 'tags',
                                 'severity', 'status', 'issueStatus', 'impacts') if k in issue}
    if 'line' not in row and isinstance(issue.get('textRange'), dict) and 'startLine' in issue['textRange']:
        row['line'] = issue['textRange']['startLine']
    row = safe_value(row)
    if isinstance(row.get('message'), str) and len(row['message']) > 2000:
        row.update(message=row['message'][:2000], messageTruncated=True)
    return row


def _replace_page_rows(rows, start, size):
    for pos in [pos for pos in rows if start <= int(pos) < start + size]:
        del rows[pos]


def capture_page(report, arguments, output):  # NOSONAR (S3776)
    try:
        data = json.loads(output)
    except (TypeError, ValueError):
        return
    if not isinstance(data, dict) or not isinstance(data.get('issues'), list):
        return
    info = _page_info(data, arguments)
    if info is None:
        return
    page, size, total = info
    query = safe_value({k: v for k, v in arguments.items() if k not in ('p', 'ps')})
    if report.get('query') != query or report.get('total') != total:
        report.clear()
        report.update(query=query, total=total, rows={})
    report['size'] = size
    start = (page - 1) * size
    rows = report['rows']
    # Replace the observed range on retry, including entries removed on the server.
    _replace_page_rows(rows, start, size)
    # Leave space for the user's other deliverables, query and pagination metadata.
    room = RUNTIME['limits']['tool_output_chars'] // 2 - len(_json(report).encode())
    for i, issue in enumerate(data['issues'][:min(size, max(0, total - start))]):
        row = _issue_row(issue)
        if row is None:
            continue
        room -= len(_json(row).encode()) + len(str(start + i)) + 8
        if room < 0:
            break
        rows[str(start + i)] = row


def report_artifact(report):
    rows = report['rows']
    size, total = report['size'], report['total']
    seen, issues, missing = set(), [], 0
    for pos, row in sorted(rows.items(), key=lambda item: int(item[0])):
        if row['key'] in seen:
            continue
        seen.add(row['key'])
        issues.append(row)
        if int(pos) == missing:
            missing += 1
    # A missing middle page can be re-requested at its original size. For
    # a partially retained page resume at the exact first unretained issue.
    resume_size = size if missing % size == 0 else 1
    query = report['query']
    next_query = {**query, 'p': missing // resume_size + 1, 'ps': resume_size} if missing < total else None
    content = _json({'query': query, 'received': len(issues), 'total': total, 'issues': issues,
                     'nextQuery': next_query})
    digest = hashlib.sha256(_json(query).encode()).hexdigest()[:16]
    return {'name': f'sonar-issues-{digest}.json', 'content': content,
            'sha256': hashlib.sha256(content.encode()).hexdigest()}
