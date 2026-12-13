import os

from pprint import pprint

from src.benchmark.runner import run_benchmark
from src.datasets_definitions.irds_dbpedia_entity import dbpedia_entity
from src.engines.elasticsearch import ElasticsearchEngine

ds = dbpedia_entity()

with ElasticsearchEngine(shards=1, replicas=0) as es:
    assert es.ping(), "Elasticsearch is not reachable"

    result = run_benchmark(
        engine=es,
        dataset=ds,
        table="dbpedia",
        k=10,
        repetitions=5,
        warmup=1,
        reindex=True,
        doc_limit=50_000,   # None for the full corpus
        batch_size=5000,
    )

pprint(result.summary())
print(result.relevance.sort_values("ndcg@10").head(10))   # worst queries

os.makedirs("results", exist_ok=True)
result.runs.to_parquet("results/es_runs.parquet")         # create results/ first