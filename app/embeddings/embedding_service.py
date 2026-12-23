from array import array
from collections import OrderedDict
from hashlib import sha256
from threading import Lock

from sentence_transformers import SentenceTransformer

from app.config import settings
from app.config.logging import logger
from app.observability.metrics import (
    record_embedding_cache_event,
    record_embedding_cache_size,
)


class EmbeddingService:
    _model = None
    _embedding_cache: OrderedDict[str, bytes] = OrderedDict()
    _cache_lock = Lock()
    _model_lock = Lock()
    _model_init_lock = Lock()
    _cache_max_entries = settings.EMBEDDING_CACHE_MAX_ENTRIES
    
    def __init__(self):
        if EmbeddingService._model is None:
            with EmbeddingService._model_init_lock:
                if EmbeddingService._model is None:
                    logger.info(f"[embeddings] loading model{settings.EMBEDDING_MODEL_NAME}")
                    EmbeddingService._model = SentenceTransformer(
                        settings.EMBEDDING_MODEL_NAME
                    )
        
        self.model = EmbeddingService._model
        
    def generate(self, text:str) -> list[float]:
        if not text or not text.strip():
            return [0.0] * settings.EMBEDDINGS_DIMENSIONS
        
        with self._model_lock:
            vector = self.model.encode(text, normalize_embeddings=True)
        return vector.tolist()
    
    def generate_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []

        results: list[list[float] | None] = [None] * len(texts)
        missing: dict[str, tuple[str, list[int]]] = {}
        for index, text in enumerate(texts):
            if not text or not text.strip():
                results[index] = [0.0] * settings.EMBEDDINGS_DIMENSIONS
                continue

            key = self._cache_key(text)
            with self._cache_lock:
                cached = self._embedding_cache.get(key)
                if cached is not None:
                    self._embedding_cache.move_to_end(key)
            if cached is not None:
                results[index] = self._decode_vector(cached)
                record_embedding_cache_event("hit")
                continue

            record_embedding_cache_event("miss")
            if key not in missing:
                missing[key] = (text, [])
            missing[key][1].append(index)

        if missing:
            missing_items = list(missing.items())
            with self._model_lock:
                vectors = self.model.encode(
                    [text for _, (text, _) in missing_items],
                    normalize_embeddings=True,
                    batch_size=32,
                )
            if len(vectors) != len(missing_items):
                raise RuntimeError(
                    "Embedding model returned an unexpected number of vectors."
                )
            for (key, (_, indexes)), vector in zip(missing_items, vectors):
                encoded = array("f", vector).tobytes()
                with self._cache_lock:
                    self._embedding_cache[key] = encoded
                    self._embedding_cache.move_to_end(key)
                    while len(self._embedding_cache) > self._cache_max_entries:
                        self._embedding_cache.popitem(last=False)
                        record_embedding_cache_event("eviction")
                decoded = self._decode_vector(encoded)
                for index in indexes:
                    results[index] = decoded.copy()
            with self._cache_lock:
                cache_size = len(self._embedding_cache)
            record_embedding_cache_size(cache_size)

        if any(vector is None for vector in results):
            raise RuntimeError("Embedding batch did not produce a vector for every input.")
        return [vector for vector in results if vector is not None]

    @staticmethod
    def _cache_key(text: str) -> str:
        identity = (
            f"{settings.EMBEDDING_MODEL_NAME}\0"
            f"{settings.EMBEDDINGS_DIMENSIONS}\0{text}"
        )
        return sha256(identity.encode("utf-8")).hexdigest()

    @staticmethod
    def _decode_vector(encoded: bytes) -> list[float]:
        vector = array("f")
        vector.frombytes(encoded)
        return vector.tolist()
    