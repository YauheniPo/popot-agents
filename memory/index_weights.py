"""Read the pinned Cognee indexes only for already admissible document/chunk IDs."""

from cognee.context_global_variables import set_database_global_context_variables
from cognee.infrastructure.databases.graph import get_graph_engine
from cognee.infrastructure.databases.vector import get_vector_engine_async
from cognee.infrastructure.databases.vector.embeddings.EmbeddingGateway import (
    EmbeddingGateway,
)
from cognee.infrastructure.databases.vector.embeddings.get_embedding_engine import (
    get_embedding_engine,
)
from cognee.infrastructure.databases.vector.exceptions import CollectionNotFoundError
from cognee.modules.retrieval.utils.global_context import (
    GLOBAL_CONTEXT_SUMMARY_COLLECTION,
)
from cognee.modules.truth_subspace import align
from cognee.modules.truth_subspace.centroids import load_centroids, pad_coords
from cognee.tasks.memify.global_context_index.ids import create_document_bucket_id


async def index_factors(dataset, query, candidates):
    scope = str(dataset.id)
    raw = {text: hit.get('raw') or {} for text, hit in candidates.items()}
    async with set_database_global_context_variables(dataset.id, dataset.owner_id):
        vector = await get_vector_engine_async()
        embedding = EmbeddingGateway(get_embedding_engine())
        query_vector, = await embedding.embed_text([query[:4000]])
        try:
            buckets = await vector.search(GLOBAL_CONTEXT_SUMMARY_COLLECTION, None, query_vector=query_vector,
                                          limit=4, include_payload=True)
        except CollectionNotFoundError:
            buckets = []
        ids = {str(b.id) for b in buckets}
        factors = {text: 1.15 for text, item in raw.items()
                   if str(create_document_bucket_id(scope, str(item.get('document_id')))) in ids}
        try:
            centroids = await load_centroids(vector, scope)
        except CollectionNotFoundError:
            return factors
        if not centroids:
            return factors
        epoch = max(c.truth_epoch for c in centroids)
        coords = pad_coords(align.query_coords(query_vector, [c.centroid for c in centroids]))
        graph = await get_graph_engine()
        states = await graph.get_node_truth_state([str(item['id']) for item in raw.values() if item.get('id')])
        for text, item in raw.items():
            state = states.get(str(item.get('id')), {})
            if state.get('truth_epoch') == epoch:
                factors[text] = factors.get(text, 1) * align.truth_factor(state.get('truth_alignment', []), coords)
        return factors
