import os
from collections import Counter
from pprint import pprint

from src.datasets_definitions.irds_dbpedia_entity import dbpedia_entity

ds = dbpedia_entity()

# ir_datasets must read the files from the project, not from ~/.ir_datasets
print("=== Dataset")
print(f"name:             {ds.name}")
print(f"IR_DATASETS_HOME: {os.environ.get('IR_DATASETS_HOME')}")
print(f"schema:           {ds.schema}")

# Documents ------------------------------------------------------------------
print(f"\n=== Documents: {ds.docs_count():,}")
for doc in ds.docs(limit=3):
    # Only the schema fields (doc_id, title, text); text truncated for display
    pprint({field: value[:100] for field, value in doc.items()})

# Queries --------------------------------------------------------------------
queries = ds.queries()
print(f"\n=== Queries: {len(queries)} (prefixes: {ds.query_prefixes})")
for q in queries[:10]:
    print(f"{q.query_id:20} {q.text}")

# Relevance judgments ----------------------------------------------------------
qrels = ds.qrels()
levels = Counter(rel for judged in qrels.values() for rel in judged.values())
print(f"\n=== Qrels: {sum(levels.values()):,} judgments")
print(f"relevance levels:        {dict(sorted(levels.items()))}  (0 = judged not relevant)")
print(f"queries with judgments:  {len(qrels)} / {len(queries)}")

missing = [q.query_id for q in queries if q.query_id not in qrels]
print(f"queries without judgments: {missing or 'none'}")

relevant_per_query = [sum(rel > 0 for rel in judged.values()) for judged in qrels.values()]
print(
    "relevant docs per query: "
    f"min {min(relevant_per_query)}, max {max(relevant_per_query)}, "
    f"avg {sum(relevant_per_query) / len(relevant_per_query):.1f}"
)

# One query with its relevant documents ----------------------------------------
# The qrels doc ids must match the doc_id field of the documents: look them up
# in the ir_datasets docstore to check it and to see what "relevant" means here.
query = queries[0]
judged = qrels[query.query_id]
best = sorted(judged.items(), key=lambda item: -item[1])[:5]
print(f"\n=== Example: {query.query_id} '{query.text}'")
docstore = ds._dataset.docs_store()
for doc_id, relevance in best:
    doc = docstore.get(doc_id)
    print(f"relevance {relevance}  {doc.title}")
