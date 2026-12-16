"""Datasets loaded with ir_datasets (https://ir-datasets.com)."""

# ir_datasets reads IR_DATASETS_HOME once, when it is imported, so .env must be
# loaded first (src.constants does it). Otherwise it uses ~/.ir_datasets.
import src.constants

from collections.abc import Iterator
from itertools import islice

import ir_datasets

from src.datasets.base import Dataset, Qrels, Query
from src.engines.base import Document
from src.engines.schema import Field, FieldType, Language, TableSchema


class IRDataset(Dataset):
    def __init__(
        self,
        name: str,
        schema: TableSchema,
        id_field: str = "doc_id",
        query_prefixes: tuple[str, ...] | None = None,
        query_sources: tuple[str, ...] | None = None,
    ):
        """
        `name` is an ir_datasets id, e.g. "beir/dbpedia-entity/test".
        `schema` selects which document fields are indexed (others are dropped).
        `query_prefixes` keeps only queries whose id starts with one of them;
        None keeps all queries.
        `query_sources` reads queries and qrels from these ir_datasets ids
        instead of `name`, e.g. several TREC query sets over the same corpus.
        None reads them from `name`.
        """
        self.name = name
        self.schema = schema
        self.id_field = id_field
        self.query_prefixes = query_prefixes
        self.query_sources = query_sources
        self._dataset = ir_datasets.load(name)
        self._query_datasets = (
            [ir_datasets.load(source) for source in query_sources]
            if query_sources else [self._dataset]
        )

    def prepare_for_indexing(self) -> None:
        # BEIR builds its on-disk docstore when the document iterator opens.
        for _ in self.docs(limit=1):
            pass

    def docs(self, limit: int | None = None) -> Iterator[Document]:
        fields = list(self.schema.fields)
        for doc in islice(self._dataset.docs_iter(), limit):
            values = doc._asdict()  # ir_datasets docs are namedtuples
            yield {field: values[field] for field in fields}

    def docs_count(self) -> int:
        return self._dataset.docs_count()

    def queries(self) -> list[Query]:
        queries = [
            Query(query_id=q.query_id, text=q.text)
            for dataset in self._query_datasets
            for q in dataset.queries_iter()
            if self.query_prefixes is None or q.query_id.startswith(self.query_prefixes)
        ]
        # Merged query sources must not share ids: their qrels would mix.
        if len({q.query_id for q in queries}) != len(queries):
            raise ValueError(f"{self.name}: query ids repeat across {self.query_sources}")
        return queries

    def qrels(self) -> Qrels:
        query_ids = {q.query_id for q in self.queries()}
        qrels: Qrels = {}
        for dataset in self._query_datasets:
            for qrel in dataset.qrels_iter():
                if qrel.query_id in query_ids:
                    qrels.setdefault(qrel.query_id, {})[qrel.doc_id] = qrel.relevance
        return qrels

