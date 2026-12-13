from src.datasets_definitions.irds import IRDataset
from src.engines.schema import Field, FieldType, Language, TableSchema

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
