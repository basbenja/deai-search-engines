import json
from collections.abc import Iterable
from itertools import batched
from typing import Any

import manticoresearch

from src.constants import MANTICORE_CLUSTER, MANTICORE_URL
from src.engines.base import DocId, Document, Hit, IndexStats, SearchEngine, SearchResult
from src.engines.schema import Field, FieldType, Language, TableSchema

# FieldType -> Manticore column type
# https://manual.manticoresearch.com/Creating_a_table/Data_types
_FIELD_TYPES: dict[FieldType, str] = {
    FieldType.TEXT: "text",        # full-text indexed and stored
    FieldType.KEYWORD: "string",   # attribute: exact match, filters, sorting
    FieldType.INTEGER: "bigint",   # "int" is 32-bit *unsigned*; bigint is signed
    FieldType.FLOAT: "float",
    FieldType.BOOLEAN: "bool",
}
# A filterable TEXT field is a string attribute that is also full-text indexed
_FILTERABLE_TEXT = "string attribute indexed"

# Language -> field morphology (lowercasing is always done by the charset_table).
# Equivalent to the Elasticsearch analyzer: lowercase + Porter stemmer.
_LANGUAGE_MORPHOLOGY: dict[Language, str] = {
    Language.ENGLISH: "stem_en",
}

# Language -> Manticore's built-in stopword list ("en": 174 words). The list is
# copied into the table (stopwords_list), so it replicates with it.
# https://manual.manticoresearch.com/Creating_a_table/NLP_and_tokenization/Ignoring_stop-words
_LANGUAGE_STOPWORDS: dict[Language, str] = {
    Language.ENGLISH: "en",
}


class ManticoreEngine(SearchEngine):
    name = "manticoresearch"

    def __init__(self, url: str = MANTICORE_URL, cluster: str | None = MANTICORE_CLUSTER):
        """
        If `cluster` is set, created tables are added to that replication cluster
        and all writes go through it, so they are replicated to every node.
        None: plain local tables.
        """
        config = manticoresearch.Configuration(host=url)
        # Keep ":" unescaped in URL paths: endpoints like /<cluster>:<table>/_update/<id>
        # take the cluster in the path, and Manticore does not decode "%3A".
        config.safe_chars_for_path_param = ":"
        self.client = manticoresearch.ApiClient(config)
        self.utils_api = manticoresearch.UtilsApi(self.client)
        self.index_api = manticoresearch.IndexApi(self.client)
        self.search_api = manticoresearch.SearchApi(self.client)
        self.cluster = cluster

    # Connection ---------------------------------------------------------------

    def ping(self) -> bool:
        try:
            self._sql("SHOW STATUS LIKE 'uptime'")
            return True
        except Exception:
            return False

    def info(self) -> dict[str, Any]:
        """Version and replication cluster status (from SHOW STATUS)."""
        rows = self._sql("SHOW STATUS")
        return {
            row["Counter"]: row["Value"]
            for row in rows
            if row["Counter"] == "version" or row["Counter"].startswith("cluster_")
        }

    def close(self) -> None:
        # ApiClient has no close(): release the pooled HTTP connections directly
        self.client.rest_client.pool_manager.clear()

    # Table management ---------------------------------------------------------

    def create_table(self, table: str, schema: TableSchema) -> None:
        # Column names are backtick-quoted: dataset fields can be named like
        # reserved words (e.g. a field called "text"). morphology is a
        # table-level option in Manticore and applies to the indexed text fields.
        columns = ", ".join(
            f"`{name}` {self._column_type(field)}" for name, field in schema.fields.items()
        )
        options = ""
        if schema.language is not None:
            options = f" morphology='{_LANGUAGE_MORPHOLOGY[schema.language]}'"
            if schema.remove_stopwords:
                # stopwords_unstemmed='1': drop stopwords before stemming, as
                # Elasticsearch and PostgreSQL do. By default Manticore drops
                # them after, so "others" -> "other" would be dropped too.
                options += (
                    f" stopwords='{_LANGUAGE_STOPWORDS[schema.language]}'"
                    " stopwords_unstemmed='1'"
                )

        self._sql(f"CREATE TABLE {table} ({columns}){options}")
        if self.cluster is not None:
            self._sql(f"ALTER CLUSTER {self.cluster} ADD {table}")

    def drop_table(self, table: str) -> None:
        if not self.table_exists(table):
            return
        if self.cluster is not None and self._in_cluster(table):
            # A replicated table can't be dropped while it belongs to a cluster
            self._sql(f"ALTER CLUSTER {self.cluster} DROP {table}")
        self._sql(f"DROP TABLE {table}")

    def table_exists(self, table: str) -> bool:
        rows = self._sql(f"SHOW TABLES LIKE '{table}'")
        # LIKE treats "_" as a wildcard, so check the exact name
        return any(row["Table"] == table for row in rows)

    # Writes -------------------------------------------------------------------
    # Real-time tables make writes searchable immediately: no refresh needed.
    # Document ids in Manticore are integers; None lets Manticore generate one.

    def insert(self, table: str, doc: Document, doc_id: DocId | None = None) -> None:
        request: dict[str, Any] = {"table": table, "doc": dict(doc), **self._cluster_arg()}
        if doc_id is not None:
            request["id"] = self._check_id(doc_id)
        self.index_api.insert(request)

    def bulk_insert(
        self,
        table: str,
        docs: Iterable[Document],
        batch_size: int = 1000,
    ) -> int:
        inserted = 0
        for batch in batched(docs, batch_size):
            # NDJSON: one {"insert": ...} action per line.
            # allow_nan=False: NaN is not valid JSON, fail loudly instead.
            body = "\n".join(
                json.dumps(
                    {"insert": {"table": table, "doc": doc, **self._cluster_arg()}},
                    allow_nan=False,
                )
                for doc in batch
            ) + "\n"
            response = self.index_api.bulk(body)
            if response.errors:
                raise RuntimeError(
                    f"Bulk insert failed after {inserted} documents: {response.error}"
                )
            inserted += len(batch)
        return inserted

    def update(self, table: str, doc_id: DocId, fields: Document) -> None:
        # UPDATE can't change full-text fields, so use a partial REPLACE, which
        # works for any field (requires Manticore Buddy, included in the image).
        # https://manual.manticoresearch.com/Data_creation_and_modification/Updating_documents/REPLACE
        self.index_api.partial_replace(
            self._qualified(table), self._check_id(doc_id), {"doc": dict(fields)}
        )

    def delete(self, table: str, doc_id: DocId) -> None:
        self.index_api.delete(
            {"table": table, "id": self._check_id(doc_id), **self._cluster_arg()}
        )

    # Reads --------------------------------------------------------------------

    def search(
        self,
        table: str,
        query: str,
        fields: list[str] | None = None,
        limit: int = 10,
        source: list[str] | None = None,
        query_type: str = "keyword",
    ) -> SearchResult:
        # "*" searches all full-text fields; "f1,f2" searches only those.
        # Field entries may carry a weight ("title^3"): the field list itself
        # rejects "^", so weights go through options.field_weights instead.
        target_fields: list[str] = []
        field_weights: dict[str, float] = {}
        for f in fields or []:
            name, sep, boost = f.partition("^")
            target_fields.append(name)
            if sep:
                field_weights[name] = float(boost)
        target = ",".join(target_fields) if target_fields else "*"
        if query_type == "phrase":
            match_query = {"match_phrase": {target: query}}
        else:
            # "keyword": plain match, a doc matching any term can rank
            match_query = {"match": {target: query}}
        request: dict[str, Any] = {
            "table": table, "query": match_query, "limit": limit
        }
        if field_weights:
            request["options"] = {"field_weights": field_weights}
        if source is not None:
            request["_source"] = source
        response = self.search_api.search(request)
        hits = response.hits
        error = None
        if hits is None or (hits.hits is None and hits.total):
            error = "Manticore response is missing search hits"
        elif response.warning:
            error = "Manticore reported a search warning"
        return SearchResult(
            hits=[
                Hit(id=hit.id, score=float(hit.score), doc=hit.source or {})
                for hit in ((hits.hits or []) if hits is not None else [])
            ],
            total=hits.total if hits is not None else None,
            took_ms=float(response.took) if response.took is not None else None,
            raw=response,
            total_hits_relation=hits.total_relation if hits is not None else None,
            timed_out=bool(response.timed_out),
            error=error,
        )

    def raw_search(self, table: str, native_query: Any) -> Any:
        """
        `native_query` is either an SQL string (the table name goes inside it)
        or a JSON search body without "table", e.g. {"query": ..., "limit": 10}.
        """
        if isinstance(native_query, str):
            return self._sql(native_query)
        return self.search_api.search({**native_query, "table": table}).to_dict()

    def count(self, table: str) -> int:
        return int(self._sql(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"])

    # Stats --------------------------------------------------------------------

    def index_stats(self, table: str) -> IndexStats:
        # New writes live in the RAM chunk, which is not on disk: flush it to a
        # disk chunk first, so disk_bytes covers every document.
        self._sql(f"FLUSH RAMCHUNK {table}")
        status = {
            row["Variable_name"]: row["Value"]
            for row in self._sql(f"SHOW TABLE {table} STATUS")
        }
        # Every node holds a full copy and this client talks to one node, so
        # disk_bytes is already one copy: all the table files, i.e. the inverted
        # index (dictionary, doclists, hitlists) plus attributes and docstore.
        return IndexStats(
            size_bytes=int(status["disk_bytes"]),
            details={
                "ram_chunk_bytes": int(status["ram_chunk"]),  # should be 0 after the flush
                # Memory used by the table in searchd (RAM chunk plus the in-memory
                # structures of every disk chunk), not the size of its data.
                "ram_bytes": int(status["ram_bytes"]),
                "disk_chunks": int(status["disk_chunks"]),
                "docs": int(status["indexed_documents"]),
                "deleted_docs": int(status["killed_documents"]),
                "indexed_text_bytes": int(status["indexed_bytes"]),  # raw text indexed
                "optimizing": status["optimizing"] != "0",  # chunks merging while measured
            },
        )

    # Helpers ------------------------------------------------------------------

    def _sql(self, query: str) -> list[dict[str, Any]]:
        """Run an SQL statement and return its rows. Raises if Manticore reports an error."""
        results = self.utils_api.sql(query, raw_response=True).actual_instance
        rows = []
        for result in results:
            if result.get("error"):
                raise RuntimeError(f"Manticore SQL error: {result['error']} (query: {query})")
            rows.extend(result.get("data", []))
        return rows

    def _in_cluster(self, table: str) -> bool:
        # The cluster's tables are listed in SHOW STATUS as a comma-separated
        # value under cluster_<name>_indexes (named *_tables in some versions)
        prefix = f"cluster_{self.cluster}_"
        for row in self._sql(f"SHOW STATUS LIKE '{prefix}%'"):
            if row["Counter"] in (f"{prefix}indexes", f"{prefix}tables"):
                return table in (t.strip() for t in row["Value"].split(","))
        return False

    def _cluster_arg(self) -> dict[str, str]:
        """The "cluster" key of JSON write requests, if a cluster is used."""
        return {"cluster": self.cluster} if self.cluster is not None else {}

    def _qualified(self, table: str) -> str:
        """`cluster:table` for endpoints that take the cluster in the table name."""
        return f"{self.cluster}:{table}" if self.cluster is not None else table

    @staticmethod
    def _check_id(doc_id: DocId) -> int:
        if not isinstance(doc_id, int):
            raise TypeError(f"Manticore document ids must be integers, got {doc_id!r}")
        return doc_id

    @staticmethod
    def _column_type(field: Field) -> str:
        if field.type == FieldType.TEXT and field.filterable:
            return _FILTERABLE_TEXT
        return _FIELD_TYPES[field.type]
