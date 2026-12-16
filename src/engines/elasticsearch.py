from collections.abc import Iterable
from typing import Any

from elasticsearch import Elasticsearch, helpers

from src.constants import ES_URL
from src.engines.base import DocId, Document, Hit, IndexStats, SearchEngine, SearchResult
from src.engines.schema import Field, FieldType, Language, TableSchema

# FieldType -> Elasticsearch mapping type
_FIELD_TYPES: dict[FieldType, str] = {
    FieldType.TEXT: "text",
    FieldType.KEYWORD: "keyword",
    FieldType.INTEGER: "integer",
    FieldType.FLOAT: "float",
    FieldType.BOOLEAN: "boolean",
}

# Language -> stemmer token filter of a custom analyzer. Built by hand instead of
# using the built-in language analyzers (e.g. "english"), which always remove
# stopwords: here stopword removal is optional (TableSchema.remove_stopwords).
# https://www.elastic.co/docs/reference/text-analysis/analysis-porterstem-tokenfilter
_LANGUAGE_STEMMERS: dict[Language, str] = {
    Language.ENGLISH: "porter_stem",
}

# Language -> Elasticsearch's predefined stopword list (_english_: 33 words).
# The stop filter keeps a gap in the positions, so phrases still need it filled.
# https://www.elastic.co/docs/reference/text-analysis/analysis-stop-tokenfilter
_LANGUAGE_STOPWORDS: dict[Language, str] = {
    Language.ENGLISH: "_english_",
}

# Exact-value sub-field added to filterable TEXT fields (e.g. "brand.keyword").
# https://www.elastic.co/docs/reference/elasticsearch/mapping-reference/multi-fields
KEYWORD_SUBFIELD = "keyword"
_KEYWORD_IGNORE_ABOVE = 256  # longer values are not indexed in the sub-field


class ElasticsearchEngine(SearchEngine):
    name = "elasticsearch"

    def __init__(
        self,
        url: str = ES_URL,
        request_timeout: int = 300,
        shards: int | None = None,
        replicas: int | None = None,
    ):
        """
        `shards` and `replicas` apply to tables created by this engine.
        None keeps the Elasticsearch defaults (1 shard, 1 replica).
        """
        self.client = Elasticsearch(url, request_timeout=request_timeout)
        self.shards = shards
        self.replicas = replicas
        # Text fields per table, used by search() when no fields are given
        self._text_fields: dict[str, list[str]] = {}

    # Connection ---------------------------------------------------------------

    def ping(self) -> bool:
        return self.client.ping()

    def info(self) -> dict[str, Any]:
        return self.client.info().body

    def close(self) -> None:
        self.client.close()

    # Table management ---------------------------------------------------------

    def create_table(self, table: str, schema: TableSchema) -> None:
        settings: dict[str, Any] = {}
        if self.shards is not None:
            settings["number_of_shards"] = self.shards
        if self.replicas is not None:
            settings["number_of_replicas"] = self.replicas

        analyzer = None
        if schema.language is not None:
            analyzer = f"text_{schema.language}"
            analysis: dict[str, Any] = {}
            filters = ["lowercase"]
            if schema.remove_stopwords:
                # Before the stemmer, as in PostgreSQL and Manticore
                # (stopwords_unstemmed): the list holds unstemmed words.
                stop_filter = f"stop_{schema.language}"
                analysis["filter"] = {
                    stop_filter: {
                        "type": "stop",
                        "stopwords": _LANGUAGE_STOPWORDS[schema.language],
                    }
                }
                filters.append(stop_filter)
            filters.append(_LANGUAGE_STEMMERS[schema.language])
            analysis["analyzer"] = {
                analyzer: {"type": "custom", "tokenizer": "standard", "filter": filters}
            }
            settings["analysis"] = analysis

        mappings = {
            "properties": {
                name: self._field_mapping(field, analyzer)
                for name, field in schema.fields.items()
            }
        }

        self.client.indices.create(
            index=table, mappings=mappings, settings=settings or None
        )
        self._text_fields[table] = schema.text_fields

    def drop_table(self, table: str) -> None:
        self.client.indices.delete(index=table, ignore_unavailable=True)
        self._text_fields.pop(table, None)

    def table_exists(self, table: str) -> bool:
        return bool(self.client.indices.exists(index=table))

    # Writes -------------------------------------------------------------------
    # Single-document writes use refresh="wait_for" so the change is visible to
    # the next search/count. bulk_insert refreshes once at the end instead.

    def insert(self, table: str, doc: Document, doc_id: DocId | None = None) -> None:
        self.client.index(index=table, id=doc_id, document=doc, refresh="wait_for")

    def bulk_insert(
        self,
        table: str,
        docs: Iterable[Document],
        batch_size: int = 1000,
    ) -> int:
        inserted = self.bulk_insert_acknowledged(table, docs, batch_size)
        self.make_searchable(table)
        return inserted

    def bulk_insert_acknowledged(
        self, table: str, docs: Iterable[Document], batch_size: int = 1000
    ) -> int:
        # The document goes under "_source" so its keys are never read as
        # bulk metadata (e.g. a field called "_id").
        actions = ({"_index": table, "_source": doc} for doc in docs)
        # Raises BulkIndexError if any document fails
        success, _ = helpers.bulk(self.client, actions, chunk_size=batch_size)
        return success

    def make_searchable(self, table: str) -> bool:
        self.client.indices.refresh(index=table)
        return True

    def update(self, table: str, doc_id: DocId, fields: Document) -> None:
        self.client.update(index=table, id=doc_id, doc=fields, refresh="wait_for")

    def delete(self, table: str, doc_id: DocId) -> None:
        self.client.delete(index=table, id=doc_id, refresh="wait_for")

    # Reads --------------------------------------------------------------------

    def prepare_search(self, table: str) -> None:
        self._get_text_fields(table)

    def search(
        self,
        table: str,
        query: str,
        fields: list[str] | None = None,
        limit: int = 10,
        source: list[str] | None = None,
        query_type: str = "keyword",
    ) -> SearchResult:
        if fields is None:
            # By default, the query will look in all the text fields of the table
            fields = self._get_text_fields(table)
        # fields entries may carry a boost ("title^3"), understood natively.
        multi_match: dict[str, Any] = {"query": query, "fields": fields}
        if query_type == "phrase":
            multi_match["type"] = "phrase"
        # "keyword" keeps the default: best_fields with operator "or".
        response = self.client.search(
            index=table,
            query={"multi_match": multi_match},
            size=limit,
            source=source,  # None: the whole _source
        )
        body = response.body
        hits = body.get("hits") or {}
        matches = hits.get("hits")
        total = hits.get("total")
        shards = body.get("_shards", {})
        clusters = body.get("_clusters", {})
        error = None
        if body.get("error"):
            error = "Elasticsearch reported a search error"
        elif shards.get("failed", 0):
            error = f"Elasticsearch failed to search {shards['failed']} shard(s)"
        elif "successful" in shards and shards["successful"] < shards.get("total", 0):
            error = "Elasticsearch did not search all shards"
        elif any(clusters.get(state, 0) for state in ("failed", "partial", "skipped")):
            error = "Elasticsearch did not search all clusters"
        elif body.get("terminated_early"):
            error = "Elasticsearch terminated the search early"
        elif not isinstance(matches, list):
            error = "Elasticsearch response is missing search hits"

        return SearchResult(
            hits=[
                Hit(id=hit["_id"], score=hit["_score"], doc=hit.get("_source") or {})
                for hit in (matches if isinstance(matches, list) else [])
            ],
            total=total.get("value") if isinstance(total, dict) else total,
            took_ms=float(body["took"]) if body.get("took") is not None else None,
            raw=body,
            total_hits_relation=total.get("relation") if isinstance(total, dict) else None,
            timed_out=bool(body.get("timed_out")),
            error=error,
        )

    def raw_search(self, table: str, native_query: Any) -> Any:
        """`native_query` is a Query DSL request body, e.g. {"query": ..., "size": 10}."""
        return self.client.search(index=table, body=native_query).body

    def count(self, table: str) -> int:
        return self.client.count(index=table)["count"]

    # Stats --------------------------------------------------------------------

    def index_stats(self, table: str) -> IndexStats:
        # Read the entry of this index, not "_all", which would add up every
        # index matched if `table` were an alias or a pattern.
        body = self.client.indices.stats(
            index=table, metric=["store", "docs", "segments"]
        ).body
        stats = body["indices"][table]
        # One copy of the data: primary shards only. The store covers every
        # Lucene file (inverted index, _source, doc values), not the translog.
        primaries = stats["primaries"]
        return IndexStats(
            size_bytes=primaries["store"]["size_in_bytes"],
            details={
                "total_size_bytes": stats["total"]["store"]["size_in_bytes"],  # with replicas
                "segments": primaries["segments"]["count"],
                "docs": primaries["docs"]["count"],
                "deleted_docs": primaries["docs"]["deleted"],
            },
        )

    # Helpers ------------------------------------------------------------------

    @staticmethod
    def _field_mapping(field: Field, analyzer: str | None) -> dict[str, Any]:
        """Elasticsearch mapping of one field."""
        mapping: dict[str, Any] = {"type": _FIELD_TYPES[field.type]}
        if field.type == FieldType.TEXT:
            if analyzer is not None:
                mapping["analyzer"] = analyzer
            if field.filterable:
                mapping["fields"] = {
                    KEYWORD_SUBFIELD: {
                        "type": "keyword",
                        "ignore_above": _KEYWORD_IGNORE_ABOVE,
                    }
                }
        return mapping

    def _get_text_fields(self, table: str) -> list[str]:
        """Text fields of a table, read from its mapping the first time and cached."""
        if table not in self._text_fields:
            mapping = self.client.indices.get_mapping(index=table)
            properties = mapping[table]["mappings"].get("properties", {})
            self._text_fields[table] = [
                field for field, spec in properties.items() if spec.get("type") == "text"
            ]
        return self._text_fields[table]
