"""Engine-agnostic table definition. Each engine translates it to its own schema."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class FieldType(StrEnum):
    TEXT = "text"        # full-text searchable (analyzed)
    KEYWORD = "keyword"  # exact-match string, for filters and aggregations
    INTEGER = "integer"
    FLOAT = "float"
    BOOLEAN = "boolean"


class Language(StrEnum):
    """Language used to stem text fields (lowercase + stemmer, no stopwords)."""

    ENGLISH = "english"


@dataclass(frozen=True)
class Field:
    type: FieldType
    # Only for TEXT fields: also index the exact value, so the field can be used
    # in filters, sorting and aggregations (KEYWORD and numeric fields already can).
    filterable: bool = False

    def __post_init__(self) -> None:
        if self.filterable and self.type != FieldType.TEXT:
            raise ValueError(
                f"filterable only applies to TEXT fields, not {self.type}"
            )


@dataclass(frozen=True)
class TableSchema:
    fields: Mapping[str, Field]
    language: Language | None = None  # None: no stemming

    @property
    def text_fields(self) -> list[str]:
        return [
            name for name, field in self.fields.items()
            if field.type == FieldType.TEXT
        ]
