import json
from collections.abc import Iterable
from itertools import batched
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from src.constants import (
    POSTGRES_DB,
    POSTGRES_HOST,
    POSTGRES_PASSWORD,
    POSTGRES_PORT,
    POSTGRES_USER,
)
from src.engines.base import DocId, Document, Hit, IndexStats, SearchEngine, SearchResult
from src.engines.schema import FieldType, Language, TableSchema

# FieldType -> PostgreSQL column type. Any column can be filtered, sorted and
# aggregated, so `filterable` needs no extra column (a B-tree index would only
# make those operations faster).
_FIELD_TYPES: dict[FieldType, str] = {
    FieldType.TEXT: "text",
    FieldType.KEYWORD: "text",
    FieldType.INTEGER: "bigint",
    FieldType.FLOAT: "real",        # 32-bit, like "float" in ES and Manticore
    FieldType.BOOLEAN: "boolean",
}

# Language -> Snowball stemmer. The built-in "english" configuration also removes
# stopwords (english.stop: 127 words, checked before stemming), which is used as
# is with TableSchema.remove_stopwords. Otherwise a copy without them is created
# (see _ensure_ts_config): lowercase + stemmer, stopwords kept.
# Snowball "english" is Porter2; ES (porter_stem) and Manticore (stem_en) use the
# original Porter stemmer, so a few words stem differently.
_SNOWBALL_LANGUAGES: dict[Language, str] = {
    Language.ENGLISH: "english",
}
# No stemming: lowercase only
_NO_STEMMING_CONFIG = "simple"

# Internal columns, prefixed with "_" so they can't clash with dataset fields
_PK = "_pk"             # engine-generated document id (Hit.id, update, delete)
_TSV_PREFIX = "_tsv_"   # one tsvector column per TEXT field: "_tsv_<field>"

_RANK_FUNCTIONS = ("ts_rank", "ts_rank_cd")


class PostgresEngine(SearchEngine):
    name = "postgres"

    def __init__(
        self,
        host: str = POSTGRES_HOST,
        port: str | int = POSTGRES_PORT,
        user: str = POSTGRES_USER,
        password: str = POSTGRES_PASSWORD,
        dbname: str = POSTGRES_DB,
        rank_function: str = "ts_rank",
        rank_normalization: int = 1,
        statement_timeout_ms: int = 300_000,
    ):
        """
        `rank_function`: ts_rank (term frequency) or ts_rank_cd (cover density,
        rewards query terms that appear close together).
        `rank_normalization`: bit mask for document-length normalization. 0 = none,
        1 = divide by 1 + log(length), 2 = divide by length, ... (see the docs on
        "Ranking Search Results").
        `statement_timeout_ms`: server-side query timeout. 300 s, the same as the
        Elasticsearch client's request_timeout.
        """
        if rank_function not in _RANK_FUNCTIONS:
            raise ValueError(f"rank_function must be one of {_RANK_FUNCTIONS}, got {rank_function!r}")
        self._conninfo = {
            "host": host, "port": port, "user": user, "password": password, "dbname": dbname,
        }
        self.rank_function = rank_function
        self.rank_normalization = rank_normalization
        self.statement_timeout_ms = statement_timeout_ms
        # Opened lazily: the client is created before the server is up and
        # wait_until_ready() retries ping() until it can connect.
        self._connection: psycopg.Connection | None = None
        # table -> {"ts_config", "columns", "text_fields", "tsv_columns"}, read
        # from the table comment
        self._tables: dict[str, dict[str, Any]] = {}

    # Connection ---------------------------------------------------------------

    def ping(self) -> bool:
        try:
            self._execute("SELECT 1")
            return True
        except psycopg.OperationalError:
            self._reset_connection()
            return False

    def info(self) -> dict[str, Any]:
        """Server version, the settings that affect the benchmark, and the ranking used."""
        rows = self._execute(
            "SELECT name, setting, unit FROM pg_settings WHERE name = ANY(%s)",
            ([
                "server_version", "shared_buffers", "work_mem", "maintenance_work_mem",
                "effective_cache_size", "max_parallel_workers_per_gather",
                "max_parallel_maintenance_workers", "jit", "lc_ctype", "statement_timeout",
            ],),
        )
        settings = {
            row["name"]: f"{row['setting']}{row['unit'] or ''}" for row in rows
        }
        return {
            "version": settings.pop("server_version", None),
            "settings": settings,
            "rank_function": self.rank_function,
            "rank_normalization": self.rank_normalization,
        }

    def close(self) -> None:
        self._reset_connection()

    # Table management ---------------------------------------------------------

    def create_table(self, table: str, schema: TableSchema) -> None:
        for name in schema.fields:
            if name == _PK or name.startswith(_TSV_PREFIX):
                raise ValueError(f"Field name {name!r} is reserved by the Postgres engine")
        if not schema.text_fields:
            raise ValueError("The schema has no TEXT field to search")

        ts_config = self._ensure_ts_config(schema.language, schema.remove_stopwords)
        # One tsvector column per TEXT field, like one inverted index per field in
        # ES. Each column keeps its own positions, so a phrase can't span two
        # fields (with a single tsvector joined with ||, the last word of one
        # field and the first word of the next one would be adjacent).
        # to_tsvector takes the text search configuration and the text to tokenize.
        # coalesce: a NULL field would give a NULL tsvector, which never matches.
        tsv_columns = {name: _tsv_column(name) for name in schema.text_fields}
        columns = [
            # BY DEFAULT (not ALWAYS) so insert() can set an explicit id
            sql.SQL("{} bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY").format(
                sql.Identifier(_PK)
            ),
            *(
                sql.SQL("{} {}").format(sql.Identifier(name), sql.SQL(_FIELD_TYPES[field.type]))
                for name, field in schema.fields.items()
            ),
            # STORED: computed once at insert time (so tokenizing is part of the
            # ingestion cost, as in ES and Manticore). Since PostgreSQL 18 generated
            # columns are VIRTUAL by default, and a virtual column can't be indexed.
            *(
                sql.SQL(
                    "{} tsvector GENERATED ALWAYS AS (to_tsvector({}, coalesce({}, ''))) STORED"
                ).format(sql.Identifier(tsv), sql.Literal(ts_config), sql.Identifier(name))
                for name, tsv in tsv_columns.items()
            ),
        ]

        self._execute(
            sql.SQL("CREATE TABLE {} ({})").format(sql.Identifier(table), sql.SQL(", ").join(columns))
        )
        # Keep what search() needs in the table itself, so another client (or
        # process) can search a table it didn't create.
        meta = {
            "ts_config": ts_config,
            "columns": list(schema.fields),
            "text_fields": schema.text_fields,
            "tsv_columns": tsv_columns,  # TEXT field -> its tsvector column
        }
        self._execute(
            sql.SQL("COMMENT ON TABLE {} IS {}").format(
                sql.Identifier(table), sql.Literal(json.dumps(meta))
            )
        )
        self._tables[table] = meta

    def drop_table(self, table: str) -> None:
        self._execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))
        self._tables.pop(table, None)

    def table_exists(self, table: str) -> bool:
        rows = self._execute(
            "SELECT 1 FROM pg_tables WHERE schemaname = current_schema() AND tablename = %s",
            (table,),
        )
        return bool(rows)

    # Writes -------------------------------------------------------------------
    # Committed rows are visible to the next query: no refresh needed. Only the
    # GIN index is deferred to make_searchable(); until then, searches still work
    # but scan the whole table.

    def insert(self, table: str, doc: Document, doc_id: DocId | None = None) -> None:
        row = {name: _clean(value) for name, value in doc.items()}
        if doc_id is not None:
            row[_PK] = self._check_id(doc_id)
        self._execute(
            sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                sql.Identifier(table),
                sql.SQL(", ").join(map(sql.Identifier, row)),
                sql.SQL(", ").join(sql.Placeholder() * len(row)),
            ),
            list(row.values()),
        )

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
        # COPY is PostgreSQL's bulk-load path. One COPY per batch: with autocommit,
        # each one is its own transaction, so each batch is committed when it ends.
        # The identity and generated columns are left out (they are computed).
        columns = self._table_meta(table)["columns"]
        copy_sql = sql.SQL("COPY {} ({}) FROM STDIN").format(
            sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, columns))
        )
        conn = self._conn()
        inserted = 0
        for batch in batched(docs, batch_size):
            with conn.cursor() as cur, cur.copy(copy_sql) as copy:
                for doc in batch:
                    copy.write_row([_clean(doc.get(name)) for name in columns])
            inserted += len(batch)
        return inserted

    def make_searchable(self, table: str) -> bool:
        # Build one GIN index per tsvector column, then refresh the planner
        # statistics: without them the planner may not pick the indexes. A search
        # over several fields ORs their conditions, which the planner combines
        # with a BitmapOr of these indexes. statement_timeout is meant for
        # queries: on a large corpus the index builds can take longer, so it is
        # lifted for this transaction only.
        tsv_columns = self._table_meta(table)["tsv_columns"]
        with self._conn().transaction():
            self._execute("SET LOCAL statement_timeout = 0")
            for tsv in tsv_columns.values():
                self._execute(
                    sql.SQL("CREATE INDEX IF NOT EXISTS {} ON {} USING gin ({})").format(
                        sql.Identifier(_gin_index(table, tsv)),
                        sql.Identifier(table),
                        sql.Identifier(tsv),
                    )
                )
            self._execute(sql.SQL("ANALYZE {}").format(sql.Identifier(table)))
        return True

    def update(self, table: str, doc_id: DocId, fields: Document) -> None:
        # The tsvector column is regenerated automatically
        self._execute(
            sql.SQL("UPDATE {} SET {} WHERE {} = %s").format(
                sql.Identifier(table),
                sql.SQL(", ").join(
                    sql.SQL("{} = %s").format(sql.Identifier(name)) for name in fields
                ),
                sql.Identifier(_PK),
            ),
            [*(_clean(value) for value in fields.values()), self._check_id(doc_id)],
        )

    def delete(self, table: str, doc_id: DocId) -> None:
        self._execute(
            sql.SQL("DELETE FROM {} WHERE {} = %s").format(sql.Identifier(table), sql.Identifier(_PK)),
            (self._check_id(doc_id),),
        )

    # Reads --------------------------------------------------------------------

    def prepare_search(self, table: str) -> None:
        self._table_meta(table)

    def search(
        self,
        table: str,
        query: str,
        fields: list[str] | None = None,
        limit: int = 10,
        source: list[str] | None = None,
        query_type: str = "keyword",
    ) -> SearchResult:
        meta = self._table_meta(table)
        ts_config = sql.Literal(meta["ts_config"])
        tsv_columns: dict[str, str] = meta["tsv_columns"]

        # Fields to search and their boosts ("title^3" -> title, 3.0). None (or
        # []) searches every TEXT field, like ES and Manticore.
        boosts: dict[str, float] = {}
        for entry in fields or list(tsv_columns):
            name, sep, boost = entry.partition("^")
            if name not in tsv_columns:
                raise ValueError(f"{name!r} is not a TEXT field of table {table!r}")
            boosts[name] = float(boost) if sep else 1.0

        if query_type == "keyword":
            # plainto_tsquery joins the terms with AND (&), but a match query in
            # ES and Manticore needs only one of them (OR). Rewrite every
            # operator to |: "&" between words, and "<->" between the parts of a
            # hyphenated word ("state-of-the-art"), which ES also splits into
            # independent terms. The operators are matched with the spaces around
            # them, which a lexeme can't contain, so lexemes are never altered.
            # CAST(... AS tsquery) and not "...::tsquery": the expression goes in
            # the FROM clause, which accepts function calls (CAST counts as one)
            # but not the :: operator.
            tsquery = sql.SQL(
                r"CAST(regexp_replace(plainto_tsquery({}, %(query)s)::text,"
                r" ' (&|<->|<\d+>) ', ' | ', 'g') AS tsquery)"
            ).format(ts_config)
        elif query_type == "phrase":
            # phraseto_tsquery joins the terms with <-> ("followed by"), so they
            # must appear consecutively and in order (slop 0, as in ES and
            # Manticore). Each field has its own tsvector, so the phrase can't
            # span two fields.
            tsquery = sql.SQL("phraseto_tsquery({}, %(query)s)").format(ts_config)
        else:
            raise ValueError(f"Unknown query_type {query_type!r}: expected 'keyword' or 'phrase'")

        # A document matches if any of the fields matches. Each condition can use
        # its field's GIN index, and the planner combines them with a BitmapOr.
        where = sql.SQL(" OR ").join(
            sql.SQL("{} @@ q").format(sql.Identifier(tsv_columns[name])) for name in boosts
        )
        # Score: the best field, like ES multi_match best_fields (dis_max with
        # tie_breaker 0). A field that doesn't match counts 0: the rank functions
        # ignore the phrase operator, so a field holding the terms in another
        # order would otherwise still get a score.
        field_scores = [
            sql.SQL("CASE WHEN {tsv} @@ q THEN {boost} * {rank}({tsv}, q, {norm}) ELSE 0 END").format(
                tsv=sql.Identifier(tsv_columns[name]),
                boost=sql.Literal(boost),
                rank=sql.SQL(self.rank_function),  # validated in __init__
                norm=sql.Literal(self.rank_normalization),
            )
            for name, boost in boosts.items()
        ]
        score = sql.SQL("GREATEST({})").format(sql.SQL(", ").join(field_scores))

        returned = meta["columns"] if source is None else source
        select_list = sql.SQL(", ").join(
            [
                sql.Identifier(_PK),
                *map(sql.Identifier, returned),
                sql.SQL("{} AS {}").format(score, sql.Identifier("_score")),
            ]
        )
        # _pk breaks ties, so equal scores always come back in the same order
        statement = sql.SQL(
            "SELECT {select} FROM {table}, {tsquery} AS q WHERE {where} "
            "ORDER BY _score DESC, {pk} LIMIT %(limit)s"
        ).format(
            select=select_list,
            table=sql.Identifier(table),
            tsquery=tsquery,
            where=where,
            pk=sql.Identifier(_PK),
        )

        try:
            rows = self._execute(statement, {"query": query, "limit": limit})
        except psycopg.errors.QueryCanceled as exc:
            # statement_timeout reached. The connection is still usable (autocommit).
            return SearchResult(
                hits=[], total=None, took_ms=None, raw=None, timed_out=True, error=str(exc).strip()
            )

        return SearchResult(
            hits=[
                Hit(
                    id=row[_PK],
                    score=float(row["_score"]),
                    doc={name: row[name] for name in returned},
                )
                for row in rows
            ],
            # The number of matches would need a separate count of every match,
            # which would inflate the measured latency.
            total=None,
            # PostgreSQL does not report the server-side execution time
            took_ms=None,
            raw=rows,
        )

    def raw_search(self, table: str, native_query: Any) -> Any:
        """
        `native_query` is an SQL string (the table name goes inside it) or a
        (sql, params) tuple. Returns the rows as dicts.
        """
        if isinstance(native_query, tuple):
            query, params = native_query
            return self._execute(query, params)
        return self._execute(native_query)

    def count(self, table: str) -> int:
        rows = self._execute(
            sql.SQL("SELECT count(*) AS n FROM {}").format(sql.Identifier(table))
        )
        return int(rows[0]["n"])

    # Stats --------------------------------------------------------------------

    def index_stats(self, table: str) -> IndexStats:
        # Sizes are read from the relation files, which grow as soon as pages are
        # allocated (even if they are still dirty in shared_buffers): no flush is
        # needed. There are no replicas, so this is already one copy.
        # pg_total_relation_size = pg_table_size (heap, TOAST, free space and
        # visibility maps) + pg_indexes_size (GIN indexes and primary key B-tree).
        # A GIN index is 0 until make_searchable() builds it.
        # n_live_tup / n_dead_tup are estimates from the cumulative statistics,
        # refreshed by the ANALYZE in make_searchable().
        rows = self._execute(
            """
            SELECT pg_total_relation_size(rel.id) AS total_bytes,
                   pg_table_size(rel.id)          AS table_bytes,
                   pg_indexes_size(rel.id)        AS indexes_bytes,
                   s.n_live_tup AS docs,
                   s.n_dead_tup AS deleted_docs
            FROM (SELECT quote_ident(%s)::regclass::oid AS id) AS rel
            LEFT JOIN pg_stat_user_tables AS s ON s.relid = rel.id
            """,
            (table,),
        )
        row = rows[0]

        # One GIN index per TEXT field: the inverted indexes alone
        tsv_columns: dict[str, str] = self._table_meta(table)["tsv_columns"]
        fields = list(tsv_columns)
        gin_rows = self._execute(
            """
            SELECT coalesce(pg_relation_size(to_regclass(quote_ident(name))), 0) AS bytes
            FROM unnest(%s::text[]) WITH ORDINALITY AS i(name, n)
            ORDER BY n
            """,
            ([_gin_index(table, tsv_columns[name]) for name in fields],),
        )
        gin_bytes_by_field = {
            name: int(gin["bytes"]) for name, gin in zip(fields, gin_rows, strict=True)
        }

        return IndexStats(
            size_bytes=int(row["total_bytes"]),
            details={
                # Heap rows hold every column, including the stored tsvector columns
                "table_bytes": int(row["table_bytes"]),
                "indexes_bytes": int(row["indexes_bytes"]),
                "gin_bytes": sum(gin_bytes_by_field.values()),
                "gin_bytes_by_field": gin_bytes_by_field,
                "docs": row["docs"],
                "deleted_docs": row["deleted_docs"],
            },
        )

    # Helpers ------------------------------------------------------------------

    def _conn(self) -> psycopg.Connection:
        if self._connection is None or self._connection.closed:
            self._connection = psycopg.connect(
                **self._conninfo,
                # Autocommit: a failed statement in an open transaction would make
                # every following statement fail until a rollback.
                autocommit=True,
                row_factory=dict_row,
                options=f"-c statement_timeout={self.statement_timeout_ms}",
            )
        return self._connection

    def _reset_connection(self) -> None:
        if self._connection is not None:
            self._connection.close()
        self._connection = None

    def _execute(self, query: Any, params: Any = None) -> list[dict[str, Any]]:
        """Run one statement and return its rows ([] if it returns none)."""
        with self._conn().cursor() as cur:
            cur.execute(query, params)
            return cur.fetchall() if cur.description is not None else []

    def _table_meta(self, table: str) -> dict[str, Any]:
        """The metadata stored by create_table() in the table comment."""
        if table not in self._tables:
            rows = self._execute(
                "SELECT obj_description(to_regclass(%s), 'pg_class') AS comment",
                (sql.Identifier(table).as_string(self._conn()),),
            )
            comment = rows[0]["comment"] if rows else None
            if comment is None:
                raise RuntimeError(
                    f"Table {table!r} does not exist or was not created by PostgresEngine"
                )
            self._tables[table] = json.loads(comment)
        return self._tables[table]

    def _ensure_ts_config(self, language: Language | None, remove_stopwords: bool = False) -> str:
        """Create (once per database) the text search configuration for `language`."""
        if language is None:
            return _NO_STEMMING_CONFIG
        snowball = _SNOWBALL_LANGUAGES[language]
        if remove_stopwords:
            # Built-in configuration: Snowball stemmer with its stopword list
            return snowball
        dictionary = f"{snowball}_stem_nostop"
        config = f"{snowball}_nostop"
        with self._conn().transaction():
            if self._execute("SELECT 1 FROM pg_ts_config WHERE cfgname = %s", (config,)):
                return config
            # No StopWords option: every word is kept
            # Reference: https://www.postgresql.org/docs/current/textsearch-dictionaries.html#TEXTSEARCH-SNOWBALL-DICTIONARY
            self._execute(
                sql.SQL("CREATE TEXT SEARCH DICTIONARY {} (TEMPLATE = snowball, Language = {})").format(
                    sql.Identifier(dictionary), sql.Literal(snowball)
                )
            )
            # COPY keeps the parser and the mapping of every token type, but the
            # word types still point to the stemmer with stopwords: remap them.
            # Reference: https://www.postgresql.org/docs/current/textsearch-configuration.html#TEXTSEARCH-CONFIGURATION
            self._execute(
                sql.SQL("CREATE TEXT SEARCH CONFIGURATION {} (COPY = {})").format(
                    sql.Identifier(config), sql.Identifier(snowball)
                )
            )
            self._execute(
                sql.SQL(
                    "ALTER TEXT SEARCH CONFIGURATION {} ALTER MAPPING FOR "
                    "asciiword, word, hword, hword_part, hword_asciipart, asciihword WITH {}"
                ).format(sql.Identifier(config), sql.Identifier(dictionary))
            )
        return config

    @staticmethod
    def _check_id(doc_id: DocId) -> int:
        if not isinstance(doc_id, int):
            raise TypeError(f"Postgres document ids must be integers, got {doc_id!r}")
        return doc_id


def _clean(value: Any) -> Any:
    """PostgreSQL text can't contain NUL characters: drop them."""
    return value.replace("\x00", "") if isinstance(value, str) else value


# PostgreSQL truncates longer identifiers. Two truncated names could collide, and
# CREATE INDEX IF NOT EXISTS would then skip the second index without an error.
_MAX_IDENTIFIER_BYTES = 63


def _identifier(name: str) -> str:
    if len(name.encode()) > _MAX_IDENTIFIER_BYTES:
        raise ValueError(
            f"Identifier {name!r} is longer than {_MAX_IDENTIFIER_BYTES} bytes"
        )
    return name


def _tsv_column(field: str) -> str:
    """Name of the tsvector column of a TEXT field."""
    return _identifier(f"{_TSV_PREFIX}{field}")


def _gin_index(table: str, tsv_column: str) -> str:
    """Name of the GIN index of a tsvector column."""
    return _identifier(f"{table}{tsv_column}_gin")
