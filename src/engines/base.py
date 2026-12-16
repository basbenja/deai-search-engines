from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Self

from src.engines.schema import TableSchema

type Document = Mapping[str, Any]
type DocId = str | int


@dataclass(frozen=True)
class Hit:
    id: DocId          # engine's internal document id
    score: float
    doc: Document      # returned fields of the document


@dataclass(frozen=True)
class SearchResult:
    hits: list[Hit]          # in rank order
    total: int | None        # number of matching documents, as reported by the engine
    took_ms: float | None    # time reported by the engine (excludes network and client)
    raw: Any                 # the engine's native response
    total_hits_relation: str | None = None
    timed_out: bool = False
    error: str | None = None  # search failure or incomplete response


@dataclass(frozen=True)
class IndexStats:
    size_bytes: int           # one copy of the table: inverted index + stored documents
    details: dict[str, Any]   # engine-specific breakdown, stored as is


class SearchEngine(ABC):
    """Common interface to interact with a search engine."""

    name: str

    # Connection ---------------------------------------------------------------

    @abstractmethod
    def ping(self) -> bool:
        """Return True if the engine is reachable."""

    @abstractmethod
    def info(self) -> dict[str, Any]:
        """Return engine metadata (version, cluster settings, ...)."""

    @abstractmethod
    def close(self) -> None:
        """Release the connection."""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # Table management ---------------------------------------------------------

    @abstractmethod
    def create_table(self, table: str, schema: TableSchema) -> None:
        """Create a table/index from an engine-agnostic schema."""

    @abstractmethod
    def drop_table(self, table: str) -> None:
        """Drop a table/index. Does nothing if it does not exist."""

    @abstractmethod
    def table_exists(self, table: str) -> bool:
        """Return True if the table/index exists."""

    # Writes -------------------------------------------------------------------

    @abstractmethod
    def insert(self, table: str, doc: Document, doc_id: DocId | None = None) -> None:
        """Insert a single document."""

    @abstractmethod
    def bulk_insert(
        self,
        table: str,
        docs: Iterable[Document],
        batch_size: int = 1000,
    ) -> int:
        """Insert documents in batches. Return the number of documents inserted."""

    def bulk_insert_acknowledged(
        self, table: str, docs: Iterable[Document], batch_size: int = 1000
    ) -> int:
        """Insert documents, deferring any separate search visibility operation."""
        return self.bulk_insert(table, docs, batch_size)

    def make_searchable(self, table: str) -> bool:
        """Publish acknowledged writes and report whether an operation was required."""
        return False

    @abstractmethod
    def update(self, table: str, doc_id: DocId, fields: Document) -> None:
        """Update some fields of an existing document."""

    @abstractmethod
    def delete(self, table: str, doc_id: DocId) -> None:
        """Delete a document by id."""

    # Reads --------------------------------------------------------------------

    def prepare_search(self, table: str) -> None:
        """Resolve any search setup before issuing benchmark queries."""

    @abstractmethod
    def search(
        self,
        table: str,
        query: str,
        fields: list[str] | None = None,
        limit: int = 10,
        source: list[str] | None = None,
        query_type: str = "keyword",
    ) -> SearchResult:
        """Full-text search for `query` in `fields` (all text fields if None).

        `fields` entries may carry a boost, e.g. "title^3". `query_type` is
        "keyword" (bag-of-words) or "phrase" (exact sequence of terms).
        `source` selects the fields returned in each hit (all if None). Returning
        only the needed ones (e.g. the id) avoids transferring the whole document.
        """

    @abstractmethod
    def raw_search(self, table: str, native_query: Any) -> Any:
        """Run a query written in the engine's native language (DSL, SQL, JSON)."""

    @abstractmethod
    def count(self, table: str) -> int:
        """Return the number of documents in the table."""

    # Stats --------------------------------------------------------------------

    @abstractmethod
    def index_stats(self, table: str) -> IndexStats:
        """Return the size of the table.

        `size_bytes` covers one copy of the data (primary shards, a single node),
        excluding replicas, and includes both the index structures and the stored
        documents. The table is measured in its current state, without compacting
        it; an engine may first persist in-memory buffers to disk (e.g. Manticore's
        RAM chunk) so the size reflects what is on disk.
        """
