"""Delegation plan validation and child session tracking."""
import json

import pytest

from popot_agents.tools import ToolInputError
from popot_agents.worker.delegation_plan import DelegationPlan

FIRST = {'role': 'backend_engineer', 'task': 'Review billing', 'work_key': 'billing'}
SECOND = {'role': 'backend_engineer', 'task': 'Review exports', 'work_key': 'exports'}


@pytest.mark.parametrize('arguments,diagnostic', [
    ('{', 'JSON object'),
    (json.dumps({'steps': [{**FIRST, 'integration_owner': True}, {**SECOND, 'integration_owner': True}]}),
     'one integration_owner'),
    (json.dumps({'steps': [FIRST, {**SECOND, 'integration_owner': True, 'stage': 'consultation'}]}),
     'integration_owner'),
    (json.dumps({'steps': []}), '2 to 5 steps'),
    (json.dumps({'steps': [FIRST, {**SECOND, 'stage': 'pr_readiness'}]}), 'assigned PR'),
    (json.dumps({'steps': [{**FIRST, 'extra': True}, SECOND]}), 'Use only role'),
    (json.dumps({'steps': [{**FIRST, 'revision': 'abc'}, SECOND]}), 'full commit SHA'),
])
def test_invalid_plan_is_rejected_before_dispatch(arguments, diagnostic):
    with pytest.raises(ToolInputError, match=diagnostic):
        DelegationPlan({'id': 'plan', 'function': {'arguments': arguments}}, {'backend_engineer'}, 5)


@pytest.mark.parametrize('reply', ['not-json', json.dumps({'sessionId': 'short'})])
def test_invalid_child_reply_does_not_register_a_session(reply):
    arguments = json.dumps({'steps': [FIRST, SECOND]})
    plan = DelegationPlan({'id': 'plan', 'function': {'arguments': arguments}}, {'backend_engineer'}, 5)
    assert plan.record('billing', reply) is None
    assert plan.sessions == {}


def test_plan_preserves_the_explicit_integration_owner():
    arguments = json.dumps({'steps': [FIRST, {**SECOND, 'integration_owner': True, 'after': ['billing']}]})
    plan = DelegationPlan({'id': 'plan', 'function': {'arguments': arguments}}, {'backend_engineer'}, 5)
    assert [json.loads(c['function']['arguments']).get('integration_owner') for c in plan.calls] == [None, True]
