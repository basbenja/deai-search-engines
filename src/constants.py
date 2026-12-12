import os
from dotenv import load_dotenv

_ = load_dotenv(override=True)

ES_URL = os.getenv("ES_URL", "http://localhost:9200")

MANTICORE_URL = os.getenv("MANTICORE_URL", "http://localhost:9308")
MANTICORE_MYSQL_HOST = os.getenv("MANTICORE_MYSQL_HOST", "127.0.0.1")
MANTICORE_MYSQL_PORT = os.getenv("MANTICORE_MYSQL_PORT", "9306")
MANTICORE_CLUSTER = os.getenv("MANTICORE_CLUSTER", "test")