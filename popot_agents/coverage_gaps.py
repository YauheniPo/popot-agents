"""Bounded line-level diagnostics. Only the aggregate PR criteria determine readiness."""
from concurrent.futures import ThreadPoolExecutor

MAX_FILES = 32
MAX_LOCATIONS = 256


def collect(read, *args):
    try:
        return read(*args)
    except (OSError, ValueError, RuntimeError, KeyError, IndexError, TypeError):
        return {'state': 'unknown'}


def _codecov_lines(lines, remaining):
    missed, partials = [], []
    for line in lines:
        # Codecov comparison encodes hit, miss and partial as 0, 1 and 2.
        if line['added'] and line['coverage']['head'] in (1, 2):
            number = line['number']['head']
            if type(number) is not int or number < 1:
                raise ValueError('Invalid head line')
            (missed if line['coverage']['head'] == 1 else partials).append(number)
            if len(missed) + len(partials) >= remaining:
                break
    return missed, partials


def codecov_patch(data):
    totals = data['totals']['patch']
    missing = partial = 0
    files = []
    for item in data['files']:
        missed, partials = _codecov_lines(item['lines'], MAX_LOCATIONS - missing - partial)
        if missed or partials:
            missing += len(missed)
            partial += len(partials)
            files.append({'path': item['name']['head'], 'missing_lines': missed, 'partial_lines': partials})
            if len(files) >= MAX_FILES or missing + partial >= MAX_LOCATIONS:
                break
    complete = (missing, partial) == (totals['misses'], totals['partials'])
    return {'state': 'complete' if complete else 'partial', 'files': files}


def _affected_files(read, project, number):
    for page in range(1, 11):
        tree = read('measures/component_tree', component=project, qualifiers='FIL', ps=500, p=page,
                    metricKeys='new_uncovered_lines,new_uncovered_conditions')
        base = tree['baseComponent']
        if base['key'] != project or base['pullRequest'] != str(number):
            raise ValueError('Unexpected Sonar PR')
        for component in tree['components']:
            if any(int(m['periods'][0]['value']) for m in component['measures']):
                yield component
        paging = tree['paging']
        if page * paging['pageSize'] >= paging['total']:
            break


def _sonar_file(read, component):
    sources = read('sources/lines', key=component['key'], **{'from': 1, 'to': 10000})['sources']
    missed, conditions = [], {}
    for row in sources:
        if row.get('isNew') is not True:
            continue
        if row.get('lineHits') == 0:
            missed.append(row['line'])
        if row.get('conditions', 0) > row.get('coveredConditions', 0):
            conditions[str(row['line'])] = row['conditions'] - row['coveredConditions']
        if len(missed) + len(conditions) >= MAX_LOCATIONS:
            break
    return {'path': component['path'], 'missing_lines': missed, 'uncovered_conditions': conditions}


def sonar_new_code(read, project, number, values):
    expected = int(values['new_uncovered_lines']), int(values['new_uncovered_conditions'])
    files = []
    if expected != (0, 0):
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = []
            for component in _affected_files(read, project, number):
                jobs.append(pool.submit(_sonar_file, read, component))
                if len(jobs) == MAX_FILES:
                    break
            locations = 0
            for job in jobs:
                item = job.result()
                locations += len(item['missing_lines']) + len(item['uncovered_conditions'])
                if locations > MAX_LOCATIONS:
                    break
                files.append(item)
    actual = (sum(len(item['missing_lines']) for item in files),
              sum(sum(item['uncovered_conditions'].values()) for item in files))
    return {'state': 'complete' if actual == expected else 'partial', 'files': files}
