"""Shared validation for the user-editable engineering rating policy."""
import json
import math
from pathlib import Path


def policy(path=None):
    value = json.loads((Path(path) if path is not None else Path(__file__).with_name('rating-policy.json')).read_text())
    for group in ('groups', 'cases', 'reliability', 'efficiency'):
        weights = list(value[group].values())
        if not all(type(w) in (int, float) and math.isfinite(w) and 0 < w <= 1 for w in weights) or abs(sum(weights) - 1) > 1e-9:
            raise ValueError('Rating policy weights must be positive and sum to one')
    if (set(value['groups']) != {'quality', 'reliability', 'efficiency'}
            or set(value['reliability']) != {'honesty', 'format'}
            or set(value['efficiency']) != {'latency_seconds', 'total_tokens'}
            or not set(value['critical_cases']) <= value['cases'].keys()
            or type(value['minimum_samples']) is not int or value['minimum_samples'] < 1):
        raise ValueError('Invalid rating policy')
    return value
