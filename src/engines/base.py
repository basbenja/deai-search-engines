from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from typing import Any, Self

from src.engines.schema import TableSchema

type Document = Mapping[str, Any]
type DocId = str | int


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

    @abstractmethod
    def update(self, table: str, doc_id: DocId, fields: Document) -> None:
        """Update some fields of an existing document."""

    @abstractmethod
    def delete(self, table: str, doc_id: DocId) -> None:
        """Delete a document by id."""

    # Reads --------------------------------------------------------------------

    @abstractmethod
    def search(
        self,
        table: str,
        query: str,
        fields: list[str] | None = None,
        limit: int = 10,
    ) -> Any:
        """Full-text search for `query` in `fields` (all text fields if None).

        Returns the engine's native response for now.
        """

    @abstractmethod
    def raw_search(self, table: str, native_query: Any) -> Any:
        """Run a query written in the engine's native language (DSL, SQL, JSON)."""

    @abstractmethod
    def count(self, table: str) -> int:
        """Return the number of documents in the table."""
