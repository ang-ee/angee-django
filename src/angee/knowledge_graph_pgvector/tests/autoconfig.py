"""Register the native fake backend before the implementation enum is bound."""

SETTINGS = {
    "ANGEE_INFERENCE_BACKEND_CLASSES.native_embedding_test": (
        "angee.knowledge_graph_pgvector.tests.support.NativeEmbeddingBackend"
    ),
}
