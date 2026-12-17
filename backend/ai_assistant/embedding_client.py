"""Phase 5-B: Independent Embedding & Rerank model channel with compact float32 vector storage."""
from __future__ import annotations

import array
import base64
import math
from typing import Any

from django.conf import settings

from . import models as m, transport
from .configuration import endpoint
from .policy import AiError
from .secrets import decrypt

EMBEDDING_BATCH_SIZE = 24
MAX_EMBEDDING_DIM = 4096
_READER_SAFE_MODEL_FIELDS = ("id", "name", "model_name", "model_type", "status", "updated_at")


def get_active_embedding_model_summary() -> dict[str, str] | None:
    row = (
        m.AiModels.objects.only(*_READER_SAFE_MODEL_FIELDS)
        .filter(status="enabled", model_type="embedding")
        .order_by("-updated_at")
        .first()
    )
    return {"id": row.id, "name": row.name, "modelName": row.model_name} if row else None


def get_active_rerank_model_summary() -> dict[str, str] | None:
    row = (
        m.AiModels.objects.only(*_READER_SAFE_MODEL_FIELDS)
        .filter(status="enabled", model_type="rerank")
        .order_by("-updated_at")
        .first()
    )
    return {"id": row.id, "name": row.name, "modelName": row.model_name} if row else None


def get_active_embedding_model() -> m.AiModels | None:
    if getattr(settings, "DJANGO_PROCESS_ROLE", "") == "ai_reader":
        return None
    return (
        m.AiModels.objects.filter(status="enabled", model_type="embedding")
        .order_by("-updated_at")
        .first()
    )


def get_active_rerank_model() -> m.AiModels | None:
    if getattr(settings, "DJANGO_PROCESS_ROLE", "") == "ai_reader":
        return None
    return (
        m.AiModels.objects.filter(status="enabled", model_type="rerank")
        .order_by("-updated_at")
        .first()
    )


def pack_vector(values: list[float]) -> tuple[str, int]:
    """L2-normalize and pack a float vector into compact little-endian float32 base64."""
    if not values or len(values) > MAX_EMBEDDING_DIM:
        raise AiError("向量维度无效", "invalid_embedding", 502)
    norm_sq = sum(float(x) * float(x) for x in values)
    norm = math.sqrt(norm_sq) if norm_sq > 0 else 1.0
    arr = array.array("f", (float(x) / norm for x in values))
    return base64.b64encode(arr.tobytes()).decode("ascii"), len(arr)


def unpack_vector(blob_b64: str) -> array.array:
    if not blob_b64:
        return array.array("f")
    raw = base64.b64decode(blob_b64)
    arr = array.array("f")
    arr.frombytes(raw)
    return arr


def cosine_similarity(vec_a: array.array, vec_b: array.array) -> float:
    """Vectors packed via pack_vector are already L2-normalized; dot product == cosine similarity."""
    if not vec_a or len(vec_a) != len(vec_b):
        return 0.0
    return float(sum(a * b for a, b in zip(vec_a, vec_b)))


def _call_embeddings_api(model: m.AiModels, texts: list[str]) -> list[list[float]]:
    base = endpoint(model.base_url)
    key = decrypt(model.api_key_encrypted)
    timeout_s = max(5.0, min(float(model.timeout_ms or 30000) / 1000.0, 60.0))
    payload = {"model": model.model_name, "input": texts}
    result = transport.bounded_json(
        base + "/embeddings",
        payload,
        {"Authorization": "Bearer " + key},
        timeout=timeout_s,
        maximum=8 * 1024 * 1024,
    )
    data = result.get("data")
    if not isinstance(data, list) or len(data) != len(texts):
        raise AiError("Embedding 接口返回条数不匹配", "invalid_embedding_response", 502)
    ordered = sorted(data, key=lambda item: int(item.get("index", 0)))
    vectors: list[list[float]] = []
    for item in ordered:
        emb = item.get("embedding")
        if not isinstance(emb, list) or not emb:
            raise AiError("Embedding 向量为空", "invalid_embedding_response", 502)
        vectors.append([float(v) for v in emb])
    return vectors


def embed_texts(texts: list[str], *, model: m.AiModels | None = None) -> tuple[list[list[float]], str]:
    target = model or get_active_embedding_model()
    if target is None or not target.api_key_encrypted:
        raise AiError("未配置可用的 Embedding 模型", "embedding_not_configured", 503)
    out: list[list[float]] = []
    for i in range(0, len(texts), EMBEDDING_BATCH_SIZE):
        batch = [t[:4000] for t in texts[i : i + EMBEDDING_BATCH_SIZE]]
        out.extend(_call_embeddings_api(target, batch))
    return out, target.id


def rerank_candidates(
    query: str,
    documents: list[str],
    *,
    model: m.AiModels | None = None,
    top_n: int = 5,
) -> list[tuple[int, float]] | None:
    """Optionally rerank top candidates using configured Rerank model; returns None on absence or error."""
    target = model or get_active_rerank_model()
    if target is None or not target.api_key_encrypted or not documents:
        return None
    try:
        base = endpoint(target.base_url)
        key = decrypt(target.api_key_encrypted)
        timeout_s = max(5.0, min(float(target.timeout_ms or 20000) / 1000.0, 30.0))
        result = transport.bounded_json(
            base + "/rerank",
            {
                "model": target.model_name,
                "query": query[:500],
                "documents": [d[:2000] for d in documents],
                "top_n": min(top_n, len(documents)),
            },
            {"Authorization": "Bearer " + key},
            timeout=timeout_s,
            maximum=2 * 1024 * 1024,
        )
        items = result.get("results") or result.get("data") or []
        if not isinstance(items, list) or not items:
            return None
        scored = []
        for item in items:
            idx = int(item.get("index"))
            score = float(item.get("relevance_score", item.get("score", 0.0)))
            if 0 <= idx < len(documents):
                scored.append((idx, score))
        scored.sort(key=lambda pair: -pair[1])
        return scored[:top_n]
    except Exception:
        return None
