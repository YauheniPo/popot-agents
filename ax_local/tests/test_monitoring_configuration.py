from ax_local.cluster import container_kubeconfig, trace_eval_dashboard
from ax_local import container_kubeconfig as compatibility
import pytest


def test_legacy_entry_point_exports_cluster_rewrite():
    assert compatibility.rewrite_for_container is container_kubeconfig.rewrite_for_container


@pytest.mark.parametrize('bad_limit', [False, 'invalid', 0, float('inf')])
def test_usage_warning_rejects_invalid_thresholds(bad_limit):
    with pytest.raises(ValueError, match='Invalid usage warning threshold for tokens'):
        trace_eval_dashboard.dashboard({'tokens': bad_limit})
