"""Disposable Chroma cache. All query candidates come from owned, ready database rows."""
import asyncio
from collections import OrderedDict
from hashlib import sha256
from functools import lru_cache
from threading import Lock

from app.config import get_settings
from app.services.gemini import embed


class VectorStore:
    def __init__(self):
        import chromadb
        from chromadb.config import Settings
        settings = get_settings()
        self.query_cache = OrderedDict()
        self.signature = f'{settings.gemini_embedding_model}-{settings.gemini_embedding_dimensions}-qa1'
        self.chroma_client = chromadb.PersistentClient(path=settings.chroma_persist_dir,
                                                       settings=Settings(anonymized_telemetry=False))
        self.collection = self.chroma_client.get_or_create_collection(
            name=f'{settings.chroma_collection_name}-{self.signature}', metadata={'hnsw:space': 'cosine'},
            embedding_function=None,
        )

    def delete_chunks(self, document_id):
        ids = self.collection.get(where={'document_id': document_id}, include=[])['ids']
        if ids:
            self.collection.delete(ids=ids)
        return len(ids)

    async def search(self, question, top_k, document_ids, user_id):
        from app.services.chunk_store import ensure_index
        ids = await ensure_index(self, user_id, document_ids)
        if not ids:
            return []
        key = (user_id, sha256(question.encode()).digest())
        if key in self.query_cache:
            vectors = self.query_cache[key]
            self.query_cache.move_to_end(key)
        else:
            vectors = await embed([f'task: question answering | query: {question}'])
            self.query_cache[key] = vectors
            if len(self.query_cache) > 128:
                self.query_cache.popitem(last=False)
        results = await asyncio.to_thread(
            self.collection.query, query_embeddings=vectors, n_results=top_k,
            where={'$and': [{'user_id': user_id}, {'document_id': {'$in': ids}}]},
            include=['documents', 'metadatas', 'distances'],
        )
        return [dict(text=text, metadata=meta, distance=dist) for text, meta, dist in zip(
            results['documents'][0], results['metadatas'][0], results['distances'][0])]


_init_lock = Lock()


@lru_cache(maxsize=1)
def _instance():
    return VectorStore()


def get_vector_store():
    with _init_lock:
        return _instance()
