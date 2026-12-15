import os
from dotenv import load_dotenv

_ = load_dotenv(override=True)

ES_URL = os.getenv("ES_URL", "http://localhost:9200")

MANTICORE_URL = os.getenv("MANTICORE_URL", "http://localhost:9308")
MANTICORE_MYSQL_HOST = os.getenv("MANTICORE_MYSQL_HOST", "127.0.0.1")
MANTICORE_MYSQL_PORT = os.getenv("MANTICORE_MYSQL_PORT", "9306")
MANTICORE_CLUSTER = os.getenv("MANTICORE_CLUSTER", "test")

POSTGRES_HOST = os.getenv("POSTGRES_HOST", "127.0.0.1")
POSTGRES_PORT = os.getenv("POSTGRES_PORT", "5439")
POSTGRES_USER = os.getenv("POSTGRES_USER", "postgres")
POSTGRES_PASSWORD = os.getenv("POSTGRES_PASSWORD", "example")
POSTGRES_DB = os.getenv("POSTGRES_DB", "postgres")

# Relevance metrics are always computed at this cutoff, independent of the
# retrieval depth k: retrieving 100 results is still evaluated as ndcg@10.
METRIC_CUTOFF = 10