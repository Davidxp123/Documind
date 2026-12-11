import asyncio
import logging
import os
import random
import threading
import time
from typing import Any, Dict, List, Optional

from fastembed import TextEmbedding
from pinecone import Pinecone, ServerlessSpec

from app.core.config import settings
from app.core.metrics import metrics

logger = logging.getLogger("docmind.pinecone")


def _retry_with_backoff(fn, max_attempts: int = 3, base_delay: float = 0.5):
    last_exc = None
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            if attempt >= max_attempts:
                break
            delay = base_delay * (2 ** (attempt - 1)) + random.uniform(0, 0.25)
            logger.warning("Pinecone operation failed (attempt %d/%d): %s; retrying in %.2fs", attempt, max_attempts, exc, delay)
            time.sleep(delay)
    raise last_exc


class PineconeStore:
    def __init__(self) -> None:
        self.pc: Optional[Pinecone] = None
        self.index = None
        self.model: Optional[TextEmbedding] = None
        self.index_name: str = settings.PINECONE_INDEX_NAME
        self.dimension: int = 384
        self._embed_lock = threading.Lock()
        self._init_lock = threading.Lock()
        self._pinecone_sem: Optional[asyncio.Semaphore] = None

    def _get_semaphore(self) -> asyncio.Semaphore:
        if self._pinecone_sem is None:
            self._pinecone_sem = asyncio.Semaphore(settings.MAX_CONCURRENT_PINECONE_CALLS)
        return self._pinecone_sem

    @staticmethod
    def user_namespace(user_id: str) -> str:
        return f"user_{user_id}"

    def init(self) -> None:
        """Load fastembed singleton and initialize Pinecone index handle (called at startup)."""
        with self._init_lock:
            if self.model is None:
                os.makedirs(settings.FASTEMBED_CACHE_DIR, exist_ok=True)
                t0 = time.monotonic()
                self.model = TextEmbedding(
                    model_name="BAAI/bge-small-en-v1.5",
                    cache_dir=settings.FASTEMBED_CACHE_DIR,
                )
                metrics.embedding_model_loaded = True
                logger.info(
                    "FastEmbed model BAAI/bge-small-en-v1.5 loaded in %.2fs",
                    time.monotonic() - t0,
                )

            if not settings.PINECONE_API_KEY:
                logger.warning("PINECONE_API_KEY not configured; vector store disabled.")
                return

            if self.index is None:
                self.pc = Pinecone(api_key=settings.PINECONE_API_KEY)
                self.index_name = settings.PINECONE_INDEX_NAME
                existing_indexes = [idx.name for idx in self.pc.list_indexes()]
                if self.index_name not in existing_indexes:
                    logger.info("Creating Pinecone index: %s", self.index_name)
                    self.pc.create_index(
                        name=self.index_name,
                        dimension=self.dimension,
                        metric="cosine",
                        spec=ServerlessSpec(cloud="aws", region="us-east-1"),
                    )
                    while not self.pc.describe_index(self.index_name).status["ready"]:
                        time.sleep(1)
                self.index = self.pc.Index(self.index_name)
                logger.info("Pinecone index '%s' ready", self.index_name)

    def embed_texts(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        if self.model is None:
            self.init()
        if self.model is None:
            return []
        with self._embed_lock:
            return [vec.tolist() for vec in self.model.embed(texts)]

    def upsert_chunk_batch(
        self,
        user_id: str,
        session_id: str,
        doc_id: str,
        filename: str,
        chunks: List[Dict[str, Any]],
        start_chunk_index: int = 0,
    ) -> int:
        """Embed a small batch of chunks and upsert to Pinecone in batches of ~100."""
        if not chunks:
            return 0
        if self.index is None:
            self.init()
        if self.index is None:
            logger.warning("Pinecone index not initialized; skipping upsert for %s", doc_id)
            return 0

        texts = [c["text"] for c in chunks]
        embeddings = self.embed_texts(texts)
        namespace = self.user_namespace(user_id)

        vectors = []
        for offset, chunk in enumerate(chunks):
            chunk_idx = start_chunk_index + offset
            vectors.append(
                {
                    "id": f"{doc_id}#{chunk_idx}",
                    "values": embeddings[offset],
                    "metadata": {
                        "document_id": doc_id,
                        "doc_id": doc_id,
                        "session_id": session_id,
                        "filename": filename,
                        "chunk_index": chunk_idx,
                        "page": chunk.get("page", 1),
                        "text": chunk["text"],
                    },
                }
            )

        for i in range(0, len(vectors), 100):
            batch = vectors[i : i + 100]
            _retry_with_backoff(
                lambda b=batch: self.index.upsert(
                    vectors=b,
                    namespace=namespace,
                    timeout=settings.PINECONE_TIMEOUT_SECONDS,
                )
            )
        return len(vectors)

    def _query_sync(
        self,
        user_id: str,
        session_id: str,
        query_text: str,
        top_k: int,
        doc_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        if self.index is None:
            self.init()
        if self.index is None:
            return {"documents": [], "metadatas": [], "distances": []}

        query_embeddings = self.embed_texts([query_text])
        if not query_embeddings:
            return {"documents": [], "metadatas": [], "distances": []}

        namespace = self.user_namespace(user_id)
        filter_dict: Dict[str, Any] = {"session_id": session_id}
        if doc_ids:
            if len(doc_ids) == 1:
                filter_dict["document_id"] = doc_ids[0]
            else:
                filter_dict["document_id"] = {"$in": doc_ids}

        results = _retry_with_backoff(
            lambda: self.index.query(
                vector=query_embeddings[0],
                top_k=top_k,
                filter=filter_dict,
                namespace=namespace,
                include_metadata=True,
                timeout=settings.PINECONE_TIMEOUT_SECONDS,
            )
        )
        matches = getattr(results, "matches", []) or []
        return {
            "documents": [[m.metadata.get("text", "") for m in matches]],
            "metadatas": [[m.metadata for m in matches]],
            "distances": [[1.0 - float(getattr(m, "score", 0.0)) for m in matches]],
        }

    async def query(
        self,
        user_id: str,
        session_id: str,
        query_text: str,
        top_k: Optional[int] = None,
        doc_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        k = top_k or settings.TOP_K
        sem = self._get_semaphore()
        async with sem:
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(self._query_sync, user_id, session_id, query_text, k, doc_ids),
                    timeout=settings.PINECONE_TIMEOUT_SECONDS + 5.0,
                )
            except Exception as exc:
                logger.error("Pinecone async query failed: %s", exc)
                return {"documents": [], "metadatas": [], "distances": []}

    def _delete_document_chunks_sync(self, user_id: str, doc_id: str) -> None:
        if self.index is None:
            self.init()
        if self.index is None:
            return

        namespace = self.user_namespace(user_id)
        prefix = f"{doc_id}#"
        try:
            ids_to_delete: List[str] = []
            for page in self.index.list(prefix=prefix, namespace=namespace, timeout=settings.PINECONE_TIMEOUT_SECONDS):
                # Pinecone SDK v9 yields either list[str] or objects with .vectors / strings
                if isinstance(page, list):
                    ids_to_delete.extend(str(v) for v in page)
                elif hasattr(page, "vectors") and page.vectors:
                    ids_to_delete.extend(str(v.id if hasattr(v, "id") else v) for v in page.vectors)
                else:
                    ids_to_delete.append(str(page))

            for i in range(0, len(ids_to_delete), 100):
                batch = ids_to_delete[i : i + 100]
                _retry_with_backoff(
                    lambda b=batch: self.index.delete(
                        ids=b,
                        namespace=namespace,
                        timeout=settings.PINECONE_TIMEOUT_SECONDS,
                    )
                )
        except Exception as exc:
            logger.warning("Pinecone prefix list/delete failed for %s (%s); attempting filter delete", doc_id, exc)
            try:
                self.index.delete(
                    filter={"document_id": doc_id},
                    namespace=namespace,
                    timeout=settings.PINECONE_TIMEOUT_SECONDS,
                )
            except Exception as inner_exc:
                logger.warning("Pinecone fallback filter delete failed for %s: %s", doc_id, inner_exc)

    async def delete_document_chunks(self, user_id: str, doc_id: str) -> None:
        await asyncio.to_thread(self._delete_document_chunks_sync, user_id, doc_id)


pinecone_store = PineconeStore()
