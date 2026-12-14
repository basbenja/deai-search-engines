from abc import ABC, abstractmethod
from collections.abc import Iterator
from dataclasses import dataclass

from src.engines.base import Document
from src.engines.schema import TableSchema

# query_id -> {doc_id -> relevance}
type Qrels = dict[str, dict[str, int]]


@dataclass(frozen=True)
class Query:
    query_id: str
    text: str


class Dataset(ABC):
    """A corpus to index, the queries to run on it, and their relevance judgments."""

    name: str
    schema: TableSchema  # table definition for the documents
    id_field: str        # document field with the dataset's doc id (used by the qrels)

    def prepare_for_indexing(self) -> None:
        """Initialize any document cache before ingestion is timed."""

    @abstractmethod
    def docs(self, limit: int | None = None) -> Iterator[Document]:
        """Documents ready to insert: only the fields in `schema`."""

    @abstractmethod
    def docs_count(self) -> int:
        """Number of documents in the corpus."""

    @abstractmethod
    def queries(self) -> list[Query]:
        """Queries to run."""

    @abstractmethod
    def qrels(self) -> Qrels:
        """Relevance judgments of the queries returned by `queries()`."""
