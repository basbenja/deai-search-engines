from src.datasets.irds import IRDataset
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

# FIQA docs are GenericDoc(doc_id, text): there is no title field.
FIQA_SCHEMA = TableSchema(
    fields={
        "doc_id": Field(FieldType.KEYWORD),
        "text": Field(FieldType.TEXT),
    },
    language=Language.ENGLISH,
)


def fiqa_entity() -> IRDataset:
    """BEIR FiQA dataset."""
    return IRDataset(
        "beir/fiqa/test",
        FIQA_SCHEMA,
    )

TREC_COVID_SCHEMA = TableSchema(
    fields={
        "doc_id": Field(FieldType.KEYWORD),
        "title": Field(FieldType.TEXT),
        "text": Field(FieldType.TEXT),
    },
    language=Language.ENGLISH,
)


def trec_covid_entity() -> IRDataset:
    """BEIR TREC-COVID dataset. Only a test split exists, so the ir_datasets
    id is "beir/trec-covid" without a split suffix."""
    return IRDataset(
        "beir/trec-covid",
        TREC_COVID_SCHEMA,
    )

# MS MARCO passage + TREC Deep Learning ---------------------------------------
# Docs: GenericDoc(doc_id, text), 8.8M passages: there is no title field.
# Queries: the judged queries of TREC DL 2019 (43) and 2020 (54), both over the
# same corpus, with deep graded judgments (0-3). Official TREC DL evaluation
# counts only grade >= 2 as relevant in binary metrics (recall, MAP).

MSMARCO_PASSAGE_SCHEMA = TableSchema(
    fields={
        "doc_id": Field(FieldType.KEYWORD),
        "text": Field(FieldType.TEXT),
    },
    language=Language.ENGLISH,
)


def msmarco_dl_entity() -> IRDataset:
    """MS MARCO passage corpus with the TREC DL 2019 + 2020 judged queries."""
    return IRDataset(
        "msmarco-passage",
        MSMARCO_PASSAGE_SCHEMA,
        query_sources=(
            "msmarco-passage/trec-dl-2019/judged",
            "msmarco-passage/trec-dl-2020/judged",
        ),
    )