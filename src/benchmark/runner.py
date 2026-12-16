"""Minimal benchmark: index a dataset into an engine, run its queries, evaluate.

    result = run_benchmark(engine, dataset, table="dbpedia")
    print(result.summary())
"""

import dataclasses
import logging
import math
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pandas as pd
from elastic_transport import ConnectionTimeout
from urllib3.exceptions import MaxRetryError, TimeoutError as UrllibTimeoutError

from src.benchmark.coverage import judgment_coverage, summarize_coverage
from src.constants import METRIC_CUTOFF
from src.benchmark.metrics import (
    latency_stats,
    ndcg_at_k,
    precision_at_k,
    recall_at_k,
    reciprocal_rank,
)
from src.datasets.base import Dataset, Qrels, Query
from src.engines.base import Document, SearchEngine

logger = logging.getLogger(__name__)

REQUEST_COLUMNS = (
    "query_id", "query_text", "repetition", "warmup", "client_ms", "server_ms",
    "returned_hits", "total_hits", "total_hits_relation", "ranking", "success", "timeout", "error",
)


@dataclass
class IndexingResult:
    docs: int
    seconds: float
    table_creation_seconds: float | None = None
    bulk_ingestion_seconds: float | None = None
    post_ingestion_readiness_seconds: float | None = None
    visibility_operation_seconds: float | None = None
    count_validation_seconds: float | None = None
    indexed_positive_ids: set[str] | None = None
    size_bytes: int | None = None                  # one copy: inverted index + stored documents
    size_details: dict[str, Any] | None = None     # engine-specific breakdown
    size_measurement_seconds: float | None = None  # not part of the indexing time

    @property
    def docs_per_second(self) -> float:
        return self.docs / self.seconds


@dataclass
class BenchmarkResult:
    engine: str
    dataset: str
    engine_info: dict[str, Any]
    indexing: IndexingResult | None
    runs: pd.DataFrame       # successful measured requests for statistical consumers
    relevance: pd.DataFrame  # one row per successful measured query repetition
    params: dict[str, Any] = field(default_factory=dict)
    timings: dict[str, float] = field(default_factory=dict)
    attempts: pd.DataFrame | None = None  # includes warm-up and failed requests
    query_count: int | None = None
    judgment_coverage: pd.DataFrame | None = None

    @property
    def expected_measured_requests(self) -> int:
        if self.query_count is None:
            return len(self.runs)
        return self.query_count * max(0, self.params["repetitions"])

    @property
    def queries_complete(self) -> bool:
        return len(self.runs) == self.expected_measured_requests and (
            self.attempts is None or bool(self.attempts["success"].all())
        )

    @property
    def relevance_by_query(self) -> pd.DataFrame:
        metrics = self.relevance.columns.drop(["query_id", "repetition"], errors="ignore")
        return self.relevance.groupby("query_id", sort=False)[list(metrics)].mean().reset_index()

    def summary(self) -> dict[str, Any]:
        summary: dict[str, Any] = {"engine": self.engine, "dataset": self.dataset}
        if self.indexing is not None:
            summary["index_docs"] = self.indexing.docs
            summary["index_seconds"] = round(self.indexing.seconds, 1)
            rate = self.indexing.docs_per_second if self.indexing.seconds > 0 else None
            summary["index_docs_per_s"] = (
                round(rate) if rate is not None and math.isfinite(rate) else None
            )
            bulk = self.indexing.bulk_ingestion_seconds
            readiness = self.indexing.post_ingestion_readiness_seconds
            if bulk is not None and readiness is not None:
                ready = bulk + readiness
                summary.update(
                    table_creation_seconds=self.indexing.table_creation_seconds,
                    bulk_ingestion_seconds=bulk,
                    post_ingestion_readiness_seconds=readiness,
                    visibility_operation_seconds=self.indexing.visibility_operation_seconds,
                    count_validation_seconds=self.indexing.count_validation_seconds,
                    bulk_docs_per_second=self.indexing.docs / bulk if bulk > 0 else None,
                    search_ready_docs_per_second=self.indexing.docs / ready if ready > 0 else None,
                )
            if self.indexing.size_bytes is not None:
                size = self.indexing.size_bytes
                docs = self.indexing.docs
                summary.update(
                    index_size_bytes=size,
                    index_size_mb=round(size / 1024**2, 2),
                    index_bytes_per_doc=round(size / docs, 1) if docs > 0 else None,
                    index_size_details=self.indexing.size_details,
                    index_size_measurement_seconds=self.indexing.size_measurement_seconds,
                )
        summary.update(self.timings)
        if self.attempts is not None:
            measured = self.attempts.loc[~self.attempts["warmup"]]
            successful = len(self.runs)
            elapsed = self.timings.get("measured_queries_seconds", 0.0)
            summary.update(
                expected_measured_requests=self.expected_measured_requests,
                attempted_measured_requests=len(measured),
                successful_measured_requests=successful,
                failed_measured_requests=len(measured) - successful,
                timed_out_requests=int(self.attempts["timeout"].sum()),
                timed_out_measured_requests=int(measured["timeout"].sum()),
                failed_warmup_requests=int((self.attempts["warmup"] & ~self.attempts["success"]).sum()),
                achieved_queries_per_second=successful / elapsed if elapsed > 0 else None,
            )
        for column in ("client_ms", "server_ms"):
            values = self.runs[column]
            for name, value in latency_stats(values if values.notna().all() else []).items():
                summary[f"{column}_{name}"] = round(value, 2) if value is not None else None
        summary["client_ms_median"] = summary["client_ms_p50"]
        for metric, mean in self.relevance_by_query.drop(columns="query_id").mean().items():
            summary[metric] = round(float(mean), 4) if pd.notna(mean) else None
        if self.judgment_coverage is not None:
            observed = self.indexing is not None and self.indexing.indexed_positive_ids is not None
            summary["judgment_coverage"] = summarize_coverage(self.judgment_coverage, observed)

        # A failed or missing repetition leaves determinism unknown for that query.
        rankings = self.runs["ranking"].map(tuple)
        stability = pd.DataFrame({
            "query_id": self.runs["query_id"], "ranking": rankings, "membership": rankings.map(frozenset),
        }).groupby("query_id").agg(
            repetitions=("ranking", "size"), orders=("ranking", "nunique"), memberships=("membership", "nunique")
        )
        if self.attempts is not None:
            stability = stability[stability["repetitions"] == self.params["repetitions"]]
        identical = int((stability["orders"] == 1).sum())
        reordered = int(((stability["memberships"] == 1) & (stability["orders"] > 1)).sum())
        summary["deterministic_queries"] = f"{identical}/{len(stability)}"
        summary["ranking_stability"] = {
            "eligible_queries": len(stability),
            "identical_rankings": identical,
            "same_membership_different_order": reordered,
            "different_membership": int((stability["memberships"] > 1).sum()),
        }
        return summary


def index_dataset(
    engine: SearchEngine,
    dataset: Dataset,
    table: str,
    doc_limit: int | None = None,
    batch_size: int = 1000,
    *,
    positive_doc_ids: set[str] | None = None,
    remove_stopwords: bool = False,
) -> IndexingResult:
    """Recreate the table, bulk insert from a prepared dataset, and verify visibility.

    Bulk ingestion includes streaming documents and request serialization.
    `remove_stopwords` overrides the dataset schema's, so the benchmark config
    decides the analysis for every engine.
    """
    schema = dataclasses.replace(dataset.schema, remove_stopwords=remove_stopwords)
    indexed_positive_ids: set[str] = set()
    streamed_docs = 0
    id_field = dataset.id_field

    def track_positives(documents: Iterator[Document], wanted_ids: set[str]) -> Iterator[Document]:
        nonlocal streamed_docs
        for doc in documents:
            streamed_docs += 1
            doc_id = doc[id_field]
            if doc_id in wanted_ids:
                indexed_positive_ids.add(doc_id)
            yield doc

    creation_start = time.perf_counter()
    engine.drop_table(table)
    engine.create_table(table, schema)
    bulk_start = time.perf_counter()

    documents = dataset.docs(limit=doc_limit)
    if positive_doc_ids:
        documents = track_positives(documents, positive_doc_ids)
    inserted = engine.bulk_insert_acknowledged(table, documents, batch_size)
    bulk_end = time.perf_counter()

    searchable_at = time.perf_counter() if engine.make_searchable(table) else bulk_end
    count = engine.count(table)
    # Check stored documents against acknowledged inserts. A short input stream
    # can still yield fewer documents than configured.
    if count != inserted:
        raise RuntimeError(f"{engine.name}: inserted {inserted} docs but the table has {count}")
    validated_at = time.perf_counter()
    # Measured after the timed phases: it can do work of its own (Manticore
    # flushes its RAM chunk), which must not count as indexing time.
    stats = engine.index_stats(table)
    size_seconds = time.perf_counter() - validated_at
    visibility_seconds = searchable_at - bulk_end
    count_seconds = validated_at - searchable_at
    coverage_observed = positive_doc_ids is not None and (not positive_doc_ids or streamed_docs == inserted)
    return IndexingResult(
        docs=inserted,
        seconds=searchable_at - bulk_start,
        table_creation_seconds=bulk_start - creation_start,
        bulk_ingestion_seconds=bulk_end - bulk_start,
        post_ingestion_readiness_seconds=visibility_seconds + count_seconds,
        visibility_operation_seconds=visibility_seconds,
        count_validation_seconds=count_seconds,
        indexed_positive_ids=indexed_positive_ids if coverage_observed else None,
        size_bytes=stats.size_bytes,
        size_details=stats.details,
        size_measurement_seconds=size_seconds,
    )


def run_queries(
    engine: SearchEngine,
    dataset: Dataset,
    table: str,
    k: int = 10,
    repetitions: int = 5,
    warmup: int = 1,
    *,
    fields: list[str] | None = None,
    query_type: str = "keyword",
    timings: dict[str, float] | None = None,
    on_query_count: Callable[[int], None] | None = None,
    queries: list[Query] | None = None,
) -> pd.DataFrame:
    """Run every pass in order and return one row per adapter search attempt."""
    if queries is None:
        queries = dataset.queries()
    if on_query_count is not None:
        on_query_count(len(queries))
    if queries and (warmup > 0 or repetitions > 0):
        engine.prepare_search(table)

    id_field = dataset.id_field
    source = [id_field]
    rows = []

    def run_passes(passes: range, is_warmup: bool) -> float:
        phase_start = time.perf_counter()
        for repetition in passes:
            for query in queries:
                row = dict(query_id=query.query_id, query_text=query.text, repetition=repetition, warmup=is_warmup)
                start = time.perf_counter()
                try:
                    result = engine.search(
                        table, query.text, fields=fields, limit=k, source=source,
                        query_type=query_type,
                    )
                except Exception as exc:
                    client_ms = (time.perf_counter() - start) * 1000
                    status = getattr(exc, "status_code", getattr(exc, "status", None))
                    cause = exc.reason if isinstance(exc, MaxRetryError) else exc
                    timeout = status in (408, 504) or isinstance(
                        cause, (TimeoutError, ConnectionTimeout, UrllibTimeoutError)
                    )
                    error = type(exc).__name__
                    if isinstance(status, int):
                        error = f"{error} (HTTP {status})"
                    row.update(
                        client_ms=client_ms, server_ms=None, returned_hits=None, total_hits=None,
                        total_hits_relation=None, ranking=[], success=False, timeout=timeout, error=error,
                    )
                else:
                    client_ms = (time.perf_counter() - start) * 1000
                    ranking = [hit.doc[id_field] for hit in result.hits if hit.doc.get(id_field) is not None]
                    error = result.error
                    if result.timed_out:
                        error = f"Search timed out: {error}" if error else "Search timed out"
                    elif error is None and len(ranking) != len(result.hits):
                        error = "Search hit is missing the dataset document ID"
                    row.update(
                        client_ms=client_ms, server_ms=result.took_ms, returned_hits=len(result.hits),
                        total_hits=result.total, total_hits_relation=result.total_hits_relation,
                        ranking=ranking, success=error is None, timeout=result.timed_out, error=error,
                    )
                rows.append(row)
        return time.perf_counter() - phase_start

    warmup_seconds = run_passes(range(-warmup, 0), True) if warmup > 0 else 0.0
    measured_seconds = run_passes(range(repetitions), False)
    if timings is not None:
        timings["warmup_seconds"] = warmup_seconds
        timings["measured_queries_seconds"] = measured_seconds

    attempts = pd.DataFrame(rows, columns=REQUEST_COLUMNS)
    for column in ("returned_hits", "total_hits"):
        attempts[column] = pd.array([row[column] for row in rows], dtype="Int64")
    return attempts.astype({
        "query_id": "string", "query_text": "string", "total_hits_relation": "string", "error": "string",
        "repetition": "int64", "client_ms": "float64", "server_ms": "float64",
        "warmup": "bool", "success": "bool", "timeout": "bool",
    })


def evaluate(runs: pd.DataFrame, qrels: Qrels) -> pd.DataFrame:
    """Relevance metrics at METRIC_CUTOFF for every successful measured query repetition."""
    if "warmup" in runs:
        runs = runs.loc[~runs["warmup"]]
    if "success" in runs:
        runs = runs.loc[runs["success"]]
    rows = []
    for query_id, repetition, ranking in zip(runs["query_id"], runs["repetition"], runs["ranking"]):
        judged = qrels.get(query_id, {})
        rows.append({
            "query_id": query_id,
            "repetition": repetition,
            f"ndcg@{METRIC_CUTOFF}": ndcg_at_k(ranking, judged, METRIC_CUTOFF),
            f"p@{METRIC_CUTOFF}": precision_at_k(ranking, judged, METRIC_CUTOFF),
            f"recall@{METRIC_CUTOFF}": recall_at_k(ranking, judged, METRIC_CUTOFF),
            "mrr": reciprocal_rank(ranking, judged, METRIC_CUTOFF),
        })
    columns = [
        "query_id", "repetition",
        f"ndcg@{METRIC_CUTOFF}", f"p@{METRIC_CUTOFF}", f"recall@{METRIC_CUTOFF}", "mrr",
    ]
    return pd.DataFrame(rows, columns=columns)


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
    fields: list[str] | None = None,
    query_type: str = "keyword",
    remove_stopwords: bool = False,
    prepare_dataset: bool = True,
    on_query_count: Callable[[int], None] | None = None,
) -> BenchmarkResult:
    """Index (unless `reindex` is False and the table exists), query and evaluate.

    With `doc_limit`, judgment coverage describes the indexed subset.
    Relevance metrics still use the full qrels.
    """
    should_index = reindex or not engine.table_exists(table)
    if should_index and prepare_dataset:
        dataset.prepare_for_indexing()

    benchmark_start = time.perf_counter()
    queries = dataset.queries()
    if on_query_count is not None:
        on_query_count(len(queries))
    qrels = dataset.qrels()
    positive_by_query = {
        query.query_id: {doc_id for doc_id, grade in qrels.get(query.query_id, {}).items() if grade > 0}
        for query in queries
    }
    indexing = None
    if should_index:
        positive_doc_ids = set().union(*positive_by_query.values())
        indexing = index_dataset(
            engine, dataset, table, doc_limit, batch_size,
            positive_doc_ids=positive_doc_ids, remove_stopwords=remove_stopwords,
        )

    timings = {}
    attempts = run_queries(
        engine, dataset, table, k, repetitions, warmup,
        fields=fields, query_type=query_type, timings=timings, queries=queries,
    )
    runs = attempts.loc[~attempts["warmup"] & attempts["success"]].reset_index(drop=True)
    evaluation_start = time.perf_counter()
    relevance = evaluate(runs, qrels)
    timings["relevance_evaluation_seconds"] = time.perf_counter() - evaluation_start
    coverage = judgment_coverage(positive_by_query, indexing.indexed_positive_ids if indexing is not None else None)
    benchmark_end = time.perf_counter()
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
        params={
            "k": k, "repetitions": repetitions, "warmup": warmup, "doc_limit": doc_limit,
            "fields": fields, "query_type": query_type, "remove_stopwords": remove_stopwords,
        },
        timings=timings,
        attempts=attempts,
        query_count=len(queries),
        judgment_coverage=coverage,
    )
