from ax_local import container_kubeconfig as compatibility
from ax_local.cluster import container_kubeconfig


def test_legacy_entry_point_exports_cluster_rewrite():
    assert compatibility.rewrite_for_container is container_kubeconfig.rewrite_for_container
