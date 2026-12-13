"""Minimal benchmark: index a dataset into an engine, run its queries, evaluate.

    result = run_benchmark(engine, dataset, table="dbpedia")
    print(result.summary())
"""

import logging
import time
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from src.benchmark.metrics import (
    latency_stats,
    ndcg_at_k,
    precision_at_k,
    recall_at_k,
    reciprocal_rank,
)
from src.datasets.base import Dataset, Qrels
from src.engines.base import SearchEngine

logger = logging.getLogger(__name__)


@dataclass
class IndexingResult:
    docs: int
    seconds: float
    table_creation_seconds: float | None = None
    bulk_ingestion_seconds: float | None = None
    post_ingestion_readiness_seconds: float | None = None

    @property
    def docs_per_second(self) -> float:
        return self.docs / self.seconds


@dataclass
class BenchmarkResult:
    engine: str
    dataset: str
    engine_info: dict[str, Any]
    indexing: IndexingResult | None
    runs: pd.DataFrame       # one row per (query, repetition): latencies and ranking
    relevance: pd.DataFrame  # one row per query: relevance metrics
    params: dict[str, Any] = field(default_factory=dict)
    timings: dict[str, float] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        summary: dict[str, Any] = {"engine": self.engine, "dataset": self.dataset}
        if self.indexing is not None:
            summary["index_docs"] = self.indexing.docs
            summary["index_seconds"] = round(self.indexing.seconds, 1)
            summary["index_docs_per_s"] = (
                round(self.indexing.docs_per_second) if self.indexing.seconds > 0 else None
            )
            bulk = self.indexing.bulk_ingestion_seconds
            readiness = self.indexing.post_ingestion_readiness_seconds
            if bulk is not None and readiness is not None:
                ready = bulk + readiness
                summary.update(
                    table_creation_seconds=self.indexing.table_creation_seconds,
                    bulk_ingestion_seconds=bulk,
                    post_ingestion_readiness_seconds=readiness,
                    bulk_docs_per_second=self.indexing.docs / bulk if bulk > 0 else None,
                    search_ready_docs_per_second=self.indexing.docs / ready if ready > 0 else None,
                )
        summary.update(self.timings)
        for name, value in latency_stats(self.runs["client_ms"]).items():
            summary[f"client_ms_{name}"] = round(value, 2)
        if self.runs["server_ms"].notna().all():
            for name, value in latency_stats(self.runs["server_ms"]).items():
                summary[f"server_ms_{name}"] = round(value, 2)
        for metric in self.relevance.columns.drop("query_id"):
            summary[metric] = round(float(self.relevance[metric].mean()), 4)
        # Same ranking in every repetition of a query
        rankings = self.runs.groupby("query_id")["ranking"].apply(lambda r: r.map(tuple).nunique())
        summary["deterministic_queries"] = f"{(rankings == 1).sum()}/{len(rankings)}"
        return summary


def index_dataset(
    engine: SearchEngine,
    dataset: Dataset,
    table: str,
    doc_limit: int | None = None,
    batch_size: int = 1000,
) -> IndexingResult:
    """Recreate the table, bulk insert from a prepared dataset, and verify visibility.

    Bulk ingestion includes streaming documents and request serialization.
    """
    creation_start = time.perf_counter()
    engine.drop_table(table)
    engine.create_table(table, dataset.schema)
    bulk_start = time.perf_counter()

    inserted = engine.bulk_insert_acknowledged(table, dataset.docs(limit=doc_limit), batch_size)
    bulk_end = time.perf_counter()

    engine.make_searchable(table)
    searchable_at = time.perf_counter()
    count = engine.count(table)
    if count != inserted:
        raise RuntimeError(f"{engine.name}: inserted {inserted} docs but the table has {count}")
    validated_at = time.perf_counter()
    return IndexingResult(
        docs=inserted,
        seconds=searchable_at - bulk_start,
        table_creation_seconds=bulk_start - creation_start,
        bulk_ingestion_seconds=bulk_end - bulk_start,
        post_ingestion_readiness_seconds=validated_at - bulk_end,
    )


def run_queries(
    engine: SearchEngine,
    dataset: Dataset,
    table: str,
    k: int = 10,
    repetitions: int = 5,
    warmup: int = 1,
    *,
    timings: dict[str, float] | None = None,
) -> pd.DataFrame:
    """Run every query `warmup` times (discarded), then `repetitions` times (timed).

    Each repetition runs all the queries once, so the same query never runs
    twice in a row. Hits return only the dataset's id field.
    """
    queries = dataset.queries()

    def search(text: str):
        return engine.search(table, text, limit=k, source=[dataset.id_field])

    warmup_start = time.perf_counter()
    for _ in range(warmup):
        for query in queries:
            search(query.text)
    if timings is not None:
        timings["warmup_seconds"] = time.perf_counter() - warmup_start if warmup > 0 else 0.0

    rows = []
    queries_start = time.perf_counter()
    for repetition in range(repetitions):
        for query in queries:
            start = time.perf_counter()
            result = search(query.text)
            client_ms = (time.perf_counter() - start) * 1000
            rows.append({
                "query_id": query.query_id,
                "repetition": repetition,
                "client_ms": client_ms,
                "server_ms": result.took_ms,
                "ranking": [hit.doc[dataset.id_field] for hit in result.hits],
            })
    runs = pd.DataFrame(rows)
    if timings is not None:
        timings["measured_queries_seconds"] = time.perf_counter() - queries_start
    return runs


def evaluate(runs: pd.DataFrame, qrels: Qrels, k: int = 10) -> pd.DataFrame:
    """Relevance metrics per query, from the ranking of the first repetition."""
    first = runs[runs["repetition"] == 0]
    rows = []
    for query_id, ranking in zip(first["query_id"], first["ranking"]):
        judged = qrels.get(query_id, {})
        rows.append({
            "query_id": query_id,
            f"ndcg@{k}": ndcg_at_k(ranking, judged, k),
            f"p@{k}": precision_at_k(ranking, judged, k),
            f"recall@{k}": recall_at_k(ranking, judged, k),
            "mrr": reciprocal_rank(ranking, judged, k),
        })
    return pd.DataFrame(rows)


def run_benchmark(
    engine: SearchEngine,
    dataset: Dataset,
    table: str,
    k: int = 10,
    repetitions: int = 5,
    warmup: int = 1,
    reindex: bool = True,
    doc_limit: int | None = None,
    batch_size: int = 1000,
    *,
    prepare_dataset: bool = True,
) -> BenchmarkResult:
    """Index (unless `reindex` is False and the table exists), query and evaluate.

    With `doc_limit`, only part of the corpus is indexed: useful to test the
    pipeline, but relevance metrics are then meaningless (most relevant
    documents are missing).
    """
    should_index = reindex or not engine.table_exists(table)
    if should_index and prepare_dataset:
        dataset.prepare_for_indexing()

    benchmark_start = time.perf_counter()
    indexing = None
    if should_index:
        indexing = index_dataset(engine, dataset, table, doc_limit, batch_size)

    timings = {}
    runs = run_queries(engine, dataset, table, k, repetitions, warmup, timings=timings)
    evaluation_start = time.perf_counter()
    relevance = evaluate(runs, dataset.qrels(), k)
    benchmark_end = time.perf_counter()
    timings["relevance_evaluation_seconds"] = benchmark_end - evaluation_start
    timings["benchmark_total_seconds"] = benchmark_end - benchmark_start

    try:
        engine_info = engine.info()
    except Exception:
        logger.warning("Could not read optional engine metadata from %s", engine.name)
        engine_info = {}

    return BenchmarkResult(
        engine=engine.name,
        dataset=dataset.name,
        engine_info=engine_info,
        indexing=indexing,
        runs=runs,
        relevance=relevance,
        params={"k": k, "repetitions": repetitions, "warmup": warmup, "doc_limit": doc_limit},
        timings=timings,
    )
