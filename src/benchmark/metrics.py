"""Relevance and latency metrics.

Relevance metrics take a ranking (doc ids in rank order) and the judgments of one
query ({doc_id: relevance}). Documents without a judgment count as not relevant,
and a document is relevant when its relevance is > 0.
"""

import math
from collections.abc import Mapping, Sequence

import numpy as np


def ndcg_at_k(ranking: Sequence[str], judged: Mapping[str, int], k: int) -> float:
    """Normalized DCG with linear gains (same as trec_eval / BEIR)."""
    dcg = sum(
        judged.get(doc_id, 0) / math.log2(rank + 2)
        for rank, doc_id in enumerate(ranking[:k])
    )
    ideal = sorted(judged.values(), reverse=True)[:k]
    idcg = sum(rel / math.log2(rank + 2) for rank, rel in enumerate(ideal))
    return dcg / idcg if idcg > 0 else 0.0


def precision_at_k(ranking: Sequence[str], judged: Mapping[str, int], k: int) -> float:
    """Fraction of the top k that is relevant."""
    return sum(judged.get(doc_id, 0) > 0 for doc_id in ranking[:k]) / k


def recall_at_k(ranking: Sequence[str], judged: Mapping[str, int], k: int) -> float:
    """Fraction of all relevant documents that appear in the top k."""
    n_relevant = sum(rel > 0 for rel in judged.values())
    if n_relevant == 0:
        return 0.0
    return sum(judged.get(doc_id, 0) > 0 for doc_id in ranking[:k]) / n_relevant


def reciprocal_rank(ranking: Sequence[str], judged: Mapping[str, int], k: int) -> float:
    """1 / rank of the first relevant document in the top k (0 if none)."""
    for rank, doc_id in enumerate(ranking[:k], start=1):
        if judged.get(doc_id, 0) > 0:
            return 1 / rank
    return 0.0


def latency_stats(values_ms: Sequence[float]) -> dict[str, float | None]:
    """Mean and percentiles of a list of latencies, in ms."""
    values = np.asarray(values_ms, dtype=float)
    if not values.size or not np.isfinite(values).all():
        return dict.fromkeys(("mean", "p50", "p95", "p99"))
    return {
        "mean": float(values.mean()),
        "p50": float(np.percentile(values, 50)),
        "p95": float(np.percentile(values, 95)),
        "p99": float(np.percentile(values, 99)),
    }
