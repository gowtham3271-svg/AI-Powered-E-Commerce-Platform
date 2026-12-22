import hashlib
import math
import threading
from typing import List
from app.core.config import settings

_model = None
_model_lock = threading.Lock()


def get_embedding_model():
    """Thread-safe lazy loader for SentenceTransformer model, preferring local cache."""
    global _model
    if _model is not None:
        return _model

    with _model_lock:
        if _model is not None:
            return _model
        try:
            from sentence_transformers import SentenceTransformer

            try:
                _model = SentenceTransformer(settings.EMBEDDING_MODEL_NAME, local_files_only=True)
            except Exception:
                _model = SentenceTransformer(settings.EMBEDDING_MODEL_NAME)
        except Exception as e:
            print(f"Warning: Could not load sentence-transformers ({e}). Using deterministic fallback.")
            _model = "FALLBACK"
    return _model


class EmbeddingService:
    @staticmethod
    def preload() -> None:
        """Warm up the embedding model in the background so first request is fast."""
        get_embedding_model()

    @staticmethod
    def get_embedding(text: str) -> List[float]:
        """Generates a 384-dimensional normalized vector embedding for a single string."""
        return EmbeddingService.get_embeddings([text])[0]

    @staticmethod
    def get_embeddings(texts: List[str]) -> List[List[float]]:
        """Generates 384-dimensional normalized vector embeddings for a list of strings."""
        if not texts:
            return []

        model = get_embedding_model()
        if model != "FALLBACK":
            try:
                embeddings = model.encode(texts, normalize_embeddings=True)
                return [emb.tolist() for emb in embeddings]
            except Exception as e:
                print(f"Embedding generation error: {e}. Falling back to deterministic embedding.")

        # Pure-Python deterministic 384-dimensional pseudo-semantic embedding fallback.
        # Keeps Vercel serverless bundle tiny (no numpy/PyTorch required).
        dim = settings.EMBEDDING_DIMENSION
        results: List[List[float]] = []
        for text in texts:
            vec = [0.0] * dim
            for word in text.lower().split():
                h = int(hashlib.sha256(word.encode("utf-8")).hexdigest(), 16)
                idx = h % dim
                sign = 1.0 if ((h >> 8) % 2 == 0) else -1.0
                vec[idx] += sign
            norm = math.sqrt(sum(v * v for v in vec))
            if norm > 0.0:
                vec = [v / norm for v in vec]
            results.append(vec)
        return results

    @staticmethod
    def compute_cosine_similarity(vec1: List[float], vec2: List[float]) -> float:
        """Computes cosine similarity between two vectors using pure Python stdlib math."""
        if not vec1 or not vec2:
            return 0.0
        n = min(len(vec1), len(vec2))
        dot = sum(float(vec1[i]) * float(vec2[i]) for i in range(n))
        norm_a = math.sqrt(sum(float(vec1[i]) * float(vec1[i]) for i in range(n)))
        norm_b = math.sqrt(sum(float(vec2[i]) * float(vec2[i]) for i in range(n)))
        if norm_a == 0.0 or norm_b == 0.0:
            return 0.0
        return float(dot / (norm_a * norm_b))
