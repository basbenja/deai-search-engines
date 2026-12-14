"""Judge coverage of the indexed collection against the original qrels."""

import pandas as pd


def judgment_coverage(
    positive_by_query: dict[str, set[str]], indexed_positive_ids: set[str] | None
) -> pd.DataFrame:
    """Return one row per workload query, including queries without any judgments."""
    total = pd.array([len(ids) for ids in positive_by_query.values()], dtype="Int64")
    present = pd.array(
        [
            len(ids & indexed_positive_ids) if indexed_positive_ids is not None else None
            for ids in positive_by_query.values()
        ],
        dtype="Int64",
    )
    coverage = pd.DataFrame({
        "query_id": pd.array(list(positive_by_query), dtype="string"),
        "positive_judgments": total,
        "indexed_positive_judgments": present,
    })
    denominator = coverage["positive_judgments"].where(coverage["positive_judgments"] > 0)
    coverage["positive_judgment_coverage_pct"] = 100 * coverage["indexed_positive_judgments"] / denominator
    return coverage


def summarize_coverage(coverage: pd.DataFrame, observed: bool) -> dict:
    query_count = len(coverage)
    positive = int(coverage["positive_judgments"].sum())
    available = coverage["indexed_positive_judgments"]
    present = int(available.sum()) if observed else None
    queries_with_positive = int((available > 0).sum()) if observed else None
    return {
        "query_count": query_count,
        "positive_judgments": positive,
        "indexed_positive_judgments": present,
        "positive_judgment_coverage_pct": 100 * present / positive if present is not None and positive else None,
        "queries_with_indexed_positive_judgments": queries_with_positive,
        "queries_without_indexed_positive_judgments": (
            query_count - queries_with_positive if queries_with_positive is not None else None
        ),
    }
