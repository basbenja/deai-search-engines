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
    ):
        """
        `name` is an ir_datasets id, e.g. "beir/dbpedia-entity/test".
        `schema` selects which document fields are indexed (others are dropped).
        `query_prefixes` keeps only queries whose id starts with one of them;
        None keeps all queries.
        """
        self.name = name
        self.schema = schema
        self.id_field = id_field
        self.query_prefixes = query_prefixes
        self._dataset = ir_datasets.load(name)

    def docs(self, limit: int | None = None) -> Iterator[Document]:
        fields = list(self.schema.fields)
        for doc in islice(self._dataset.docs_iter(), limit):
            values = doc._asdict()  # ir_datasets docs are namedtuples
            yield {field: values[field] for field in fields}

    def docs_count(self) -> int:
        return self._dataset.docs_count()

    def queries(self) -> list[Query]:
        return [
            Query(query_id=q.query_id, text=q.text)
            for q in self._dataset.queries_iter()
            if self.query_prefixes is None or q.query_id.startswith(self.query_prefixes)
        ]

    def qrels(self) -> Qrels:
        query_ids = {q.query_id for q in self.queries()}
        qrels: Qrels = {}
        for qrel in self._dataset.qrels_iter():
            if qrel.query_id in query_ids:
                qrels.setdefault(qrel.query_id, {})[qrel.doc_id] = qrel.relevance
        return qrels


# DBpedia-Entity --------------------------------------------------------------
# Docs: BeirTitleUrlDoc(doc_id, text, title, url). url is not indexed.
# Queries are prefixed with their source benchmark (https://github.com/iai-group/DBpedia-Entity):
#   SemSearch_ES (named entities), INEX_LD (IR-style keyword queries),
#   QALD2 (natural language questions), the rest are ListSearch.

DBPEDIA_ENTITY_SCHEMA = TableSchema(
    fields={
        "doc_id": Field(FieldType.KEYWORD),
        "title": Field(FieldType.TEXT),
        "text": Field(FieldType.TEXT),
    },
    language=Language.ENGLISH,
)


def dbpedia_entity(query_prefixes: tuple[str, ...] | None = ("INEX_LD",)) -> IRDataset:
    """beir/dbpedia-entity/test. By default, only the INEX_LD keyword queries."""
    return IRDataset(
        "beir/dbpedia-entity/test",
        DBPEDIA_ENTITY_SCHEMA,
        query_prefixes=query_prefixes,
    )
