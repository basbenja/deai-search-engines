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

# Sharded tables: Manticore's limit on shards per table. The physical shards
# are real-time tables named system.<table>_s<N>, hidden from SHOW TABLES.
_MAX_SHARDS = 3000
_SHARD_DB = "system"


class ManticoreEngine(SearchEngine):
    name = "manticoresearch"

    def __init__(
        self,
        url: str = MANTICORE_URL,
        cluster: str | None = MANTICORE_CLUSTER,
        shards: int | None = None,
        replicas: int = 0,
    ):
        """
        `shards` None: regular real-time tables. If `cluster` is set, they are
        added to that replication cluster and all writes go through it, so
        every node holds a full copy (ALTER CLUSTER ... ADD). `cluster` None:
        local tables, not replicated.

        `shards` set: sharded tables (`shards='N' rf='replicas + 1'`), like an
        Elasticsearch index with number_of_shards / number_of_replicas. Manticore
        Buddy routes writes and fans out queries; with `cluster` set, the shards
        are spread over the nodes of that replication cluster.
        https://manual.manticoresearch.com/Creating_a_table/Creating_a_sharded_table/Creating_a_sharded_table
        """
        if shards is not None and not 1 <= shards <= _MAX_SHARDS:
            raise ValueError(f"shards must be between 1 and {_MAX_SHARDS}, got {shards}")
        if replicas < 0:
            raise ValueError(f"replicas must be >= 0, got {replicas}")
        if shards is None and replicas:
            raise ValueError("replicas only applies to sharded tables (set shards)")
        self.client = self._api_client(url)
        self.utils_api = manticoresearch.UtilsApi(self.client)
        self.index_api = manticoresearch.IndexApi(self.client)
        self.search_api = manticoresearch.SearchApi(self.client)
        self.cluster = cluster
        self.shards = shards
        self.replicas = replicas
        # table -> whether it is sharded, filled lazily (see _is_sharded)
        self._sharded: dict[str, bool] = {}
        # node address -> client, to measure shards held by other nodes
        self._remote_clients: dict[str, manticoresearch.ApiClient] = {}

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
        for client in (self.client, *self._remote_clients.values()):
            client.rest_client.pool_manager.clear()
        self._remote_clients.clear()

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

        if self.shards is not None:
            # rf counts every copy of a shard, Elasticsearch's replicas only the
            # extra ones. Only DDL takes the cluster prefix: Manticore places the
            # shards on the cluster's nodes and replicates them by itself, so
            # there is no ALTER CLUSTER ... ADD.
            options += f" shards='{self.shards}' rf='{self.replicas + 1}'"
            self._sql(f"CREATE TABLE {self._qualified(table)} ({columns}){options}")
            # searchd can't parse this statement and hands it to Buddy, but its
            # parse error stays on the HTTP connection: a /bulk sent next on it
            # reports that error and rejects the whole batch. Any SQL statement
            # clears it, so check that the sharded table was created.
            if self._table_type(table) != "shard":
                raise RuntimeError(f"Sharded table {table} was not created")
            self._sharded[table] = True
            return

        self._sql(f"CREATE TABLE {table} ({columns}){options}")
        if self.cluster is not None:
            self._sql(f"ALTER CLUSTER {self.cluster} ADD {table}")
        self._sharded[table] = False

    def drop_table(self, table: str) -> None:
        if not self.table_exists(table):
            return
        if self._is_sharded(table):
            # Drops the physical shards on every node too
            self._sql(f"DROP TABLE {self._qualified(table)}")
        else:
            if self.cluster is not None and self._in_cluster(table):
                # A replicated table can't be dropped while it belongs to a cluster
                self._sql(f"ALTER CLUSTER {self.cluster} DROP {table}")
            self._sql(f"DROP TABLE {table}")
        self._sharded.pop(table, None)

    def table_exists(self, table: str) -> bool:
        return self._table_type(table) is not None

    # Writes -------------------------------------------------------------------
    # Real-time tables make writes searchable immediately: no refresh needed.
    # Document ids in Manticore are integers; None lets Manticore generate one.

    def insert(self, table: str, doc: Document, doc_id: DocId | None = None) -> None:
        request: dict[str, Any] = {"table": table, "doc": dict(doc), **self._cluster_arg(table)}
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
        cluster_arg = self._cluster_arg(table)
        for batch in batched(docs, batch_size):
            # NDJSON: one {"insert": ...} action per line.
            # allow_nan=False: NaN is not valid JSON, fail loudly instead.
            body = "\n".join(
                json.dumps(
                    {"insert": {"table": table, "doc": doc, **cluster_arg}},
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
        target = table if self._is_sharded(table) else self._qualified(table)
        self.index_api.partial_replace(
            target, self._check_id(doc_id), {"doc": dict(fields)}
        )

    def delete(self, table: str, doc_id: DocId) -> None:
        self.index_api.delete(
            {"table": table, "id": self._check_id(doc_id), **self._cluster_arg(table)}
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
        if self._is_sharded(table):
            return self._sharded_index_stats(table)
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

    def _sharded_index_stats(self, table: str) -> IndexStats:
        """One copy of every shard, each measured on a node that holds it.

        SHOW TABLE <sharded> STATUS has no disk_bytes, and the physical shards
        (system.<table>_s<N>) can't be named in SHOW TABLE ... STATUS. Their
        per-disk-chunk status (SELECT ... FROM <shard>.@status) can. It only
        counts the chunk files, not the few hundred bytes of metadata per
        shard (.meta, .settings), which don't grow with the data.
        Never run @status on the sharded table itself: it crashes searchd 32.1.3.
        """
        layout = self._sharding_status(table)
        local_tables = {row["Table"] for row in self._sql(f"SHOW TABLES FROM {_SHARD_DB}")}

        shards = []
        for shard, nodes in sorted(layout.items()):
            name = f"{_SHARD_DB}.{table}_s{shard}"
            if name in local_tables:
                node, api = "local", self.utils_api
            else:
                # Not on the node this client talks to: ask one that holds it
                node = nodes[0]
                api = self._remote_utils_api(node)
            # Same as for regular tables: flush the RAM chunk so that every
            # document is in a disk chunk, counted by @status
            self._sql(f"FLUSH RAMCHUNK {name}", api)
            chunks = self._sql(f"SELECT * FROM {name}.@status", api)
            shards.append({
                "shard": shard,
                "node": node,
                "disk_chunks": len(chunks),
                **{
                    key: sum(int(chunk[key]) for chunk in chunks)
                    for key in (
                        "disk_bytes", "ram_bytes", "indexed_documents",
                        "killed_documents", "indexed_bytes",
                    )
                },
                "optimizing": any(int(chunk["optimizing"]) for chunk in chunks),
            })

        def total(key: str) -> int:
            return sum(s[key] for s in shards)

        return IndexStats(
            size_bytes=total("disk_bytes"),
            details={
                "shards": len(shards),
                "rf": self.replicas + 1 if self.shards is not None else None,
                "ram_bytes": total("ram_bytes"),
                "disk_chunks": total("disk_chunks"),
                "docs": total("indexed_documents"),
                "deleted_docs": total("killed_documents"),
                "indexed_text_bytes": total("indexed_bytes"),
                "optimizing": any(s["optimizing"] for s in shards),
                "per_shard": shards,
            },
        )

    # Helpers ------------------------------------------------------------------

    def _sql(self, query: str, api: manticoresearch.UtilsApi | None = None) -> list[dict[str, Any]]:
        """Run an SQL statement and return its rows. Raises if Manticore reports an error.

        `api`: the node to run it on (default: the one this client talks to).
        """
        api = api or self.utils_api
        results = api.sql(query, raw_response=True).actual_instance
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

    def _cluster_arg(self, table: str) -> dict[str, str]:
        """The "cluster" key of JSON write requests, if a cluster is used.

        Sharded tables take writes by their plain name: Manticore routes them.
        """
        if self.cluster is None or self._is_sharded(table):
            return {}
        return {"cluster": self.cluster}

    def _table_type(self, table: str) -> str | None:
        """"rt", "shard", "distributed", ... or None if the table doesn't exist."""
        rows = self._sql(f"SHOW TABLES LIKE '{table}'")
        # LIKE treats "_" as a wildcard, so check the exact name
        return next((row["Type"] for row in rows if row["Table"] == table), None)

    def _is_sharded(self, table: str) -> bool:
        # Cached: every write asks. A table created elsewhere (e.g. a run with
        # reindex=False) is looked up once.
        if table not in self._sharded:
            table_type = self._table_type(table)
            if table_type is None:
                return False  # not cached: it may be created later
            self._sharded[table] = table_type == "shard"
        return self._sharded[table]

    def _sharding_status(self, table: str) -> dict[int, list[str]]:
        """shard number -> nodes holding an active copy of it."""
        rows = self._sql(f"SHOW SHARDING STATUS {table}")
        if not rows and self.cluster is not None:
            rows = self._sql(f"SHOW SHARDING STATUS {self.cluster}:{table}")
        if not rows:
            raise RuntimeError(f"Manticore reports no shards for table {table}")
        layout: dict[int, list[str]] = {}
        for row in rows:
            nodes = layout.setdefault(int(row["shard"]), [])
            if row["status"] == "active":
                nodes.append(row["node"])
        missing = [shard for shard, nodes in layout.items() if not nodes]
        if missing:
            raise RuntimeError(f"Table {table}: shards {missing} have no active copy")
        return layout

    def _remote_utils_api(self, node: str) -> manticoresearch.UtilsApi:
        """A UtilsApi for another node, by the address SHOW SHARDING STATUS gives
        (its HTTP listener, e.g. 172.18.0.3:9308). Only manticore01 is published
        to the host, so this relies on the host reaching the containers' IPs on
        the Docker bridge network (true on Linux)."""
        if node not in self._remote_clients:
            self._remote_clients[node] = self._api_client(f"http://{node}")
        return manticoresearch.UtilsApi(self._remote_clients[node])

    @staticmethod
    def _api_client(url: str) -> manticoresearch.ApiClient:
        config = manticoresearch.Configuration(host=url)
        # Keep ":" unescaped in URL paths: endpoints like /<cluster>:<table>/_update/<id>
        # take the cluster in the path, and Manticore does not decode "%3A".
        config.safe_chars_for_path_param = ":"
        return manticoresearch.ApiClient(config)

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
