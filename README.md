# Comparing Search Engines: Elasticsearch vs. Manticore Search

## Deploying Elasticsearch locally

A 3-node cluster (`es01`, `es02`, `es03`) plus Kibana, defined in `elasticsearch/docker-compose.yml`. Settings such as the stack version, ports and memory limit come from `elasticsearch/.env`.

```bash
cd infra/elasticsearch
docker compose up -d
docker compose down
```

### References

- https://www.elastic.co/docs/deploy-manage/deploy/self-managed/install-elasticsearch-docker-compose
- https://www.elastic.co/docs/solutions/search/set-up/connect-with-an-sdk
- https://www.elastic.co/docs/reference/elasticsearch/clients/python

## Deploying Manticore Search locally

A 3-node [replication cluster](https://manual.manticoresearch.com/Creating_a_cluster/Setting_up_replication/Setting_up_replication) named `deai`, defined in `manticoresearch/docker-compose.yml`. Only `manticore01` is published to the host: `9306` (MySQL protocol) and `9308` (HTTP/JSON API). There is no authentication.

```bash
cd infra/manticoresearch
docker compose up -d     # first run creates the cluster; later runs restore it
docker compose down      # stops nodes 3 -> 2 -> 1; data stays in ./data
```

### How it works

Manticore has no config-based cluster discovery: clusters are created with SQL, and each node stores its membership in its data directory. The scripts in `manticoresearch/deploy/` automate this:

- **`setup.sh`**: a one-shot `setup` service. It runs `CREATE CLUSTER` on `manticore01` and `JOIN CLUSTER` on the other two, skipping nodes that are already members.
- **`bootstrap.sh`**: the entrypoint of `manticore01`. After a full shutdown, the cluster has to be restarted from the last node stopped, using `--new-cluster` ([Restarting a cluster](https://manual.manticoresearch.com/Creating_a_cluster/Setting_up_replication/Restarting_a_cluster)). The `depends_on` chain makes `manticore01` stop last, so its `grastate.dat` has `safe_to_bootstrap: 1`. The script reads that flag and adds `--new-cluster` when it is set.
- **`healthcheck.sh`**: a node is healthy when it answers SQL and is either not in a cluster yet or has `cluster_deai_status = primary`. Each node starts only after the previous one is healthy (1 → 2 → 3).

Tables are not replicated automatically. Create the table, add it to the cluster, and write with the `cluster:table` prefix:

```sql
CREATE TABLE products(title text, price float);
ALTER CLUSTER deai ADD products;
INSERT INTO deai:products(title, price) VALUES ('bag', 19.85);
```

### Recovery after a crash

If all nodes stop uncleanly (no `docker compose down`), no node gets `safe_to_bootstrap: 1`. Start `manticore01` with `--new-cluster-force` using a compose override, then start the other nodes normally ([Cluster recovery](https://manual.manticoresearch.com/Creating_a_cluster/Setting_up_replication/Cluster_recovery)):

```yaml
# new-cluster.yml
services:
  manticore01:
    entrypoint: ["docker-entrypoint.sh"]
    command: ["searchd", "-c", "/etc/manticoresearch/manticore.conf.sh", "--nodetach", "--new-cluster-force"]
```

```bash
docker compose -f docker-compose.yml -f new-cluster.yml up -d --no-deps manticore01
docker compose up -d
```

### References

- [Manticore in Docker](https://manual.manticoresearch.com/Starting_the_server/Docker#Starting-and-using-Manticore-in-Docker)
- [Setting up replication](https://manual.manticoresearch.com/Creating_a_cluster/Setting_up_replication/Setting_up_replication)
- [Restarting a cluster](https://manual.manticoresearch.com/Creating_a_cluster/Setting_up_replication/Restarting_a_cluster)
- [Cluster recovery](https://manual.manticoresearch.com/Creating_a_cluster/Setting_up_replication/Cluster_recovery)
- [Replication failover course](https://play.manticoresearch.com/replicationfail/)
- [Authentication rollout checklist (discussion #4948)](https://github.com/manticoresoftware/manticoresearch/discussions/4948)
- [Python client](https://github.com/manticoresoftware/manticoresearch-python)

## Datasets

> **Permissions note (first clone):** Docker creates missing bind-mount directories as **root**. If `infra/elasticsearch/data/` or `infra/manticoresearch/data/` ever become root-owned, the orchestrator (running as your user) cannot create `experiments/...` inside them and fails with `PermissionError`. The repo ships empty `.gitkeep` files in those roots so a fresh clone has user-owned directories. If you already hit the problem, fix it once with:
> ```bash
> sudo chown -R $USER:$USER infra/elasticsearch/data infra/manticoresearch/data
> ```

Datasets are loaded with [`ir_datasets`](https://ir-datasets.com/python.html), which stores its files under the folder set in `IR_DATASETS_HOME` (default: `~/.ir_datasets`). This project keeps them in `data/ir_datasets/`, which is git-ignored.

### Available datasets

| `dataset_name` | ir_datasets id | Documents | Queries | Indexed fields |
|---|---|---|---|---|
| `dbpedia` | `beir/dbpedia-entity/test` | 4,635,922 | 400 total, 84 kept (INEX_LD only) | `doc_id`, `title`, `text` |
| `fiqa` | `beir/fiqa/test` | 57,638 | 648 | `doc_id`, `text` (source has no title) |
| `trec_covid` | `beir/trec-covid` | 171,332 | 50 | `doc_id`, `title`, `text` |
| `msmarco_dl` | `msmarco-passage` (queries: `msmarco-passage/trec-dl-2019/judged` + `trec-dl-2020/judged`) | 8,841,823 | 97 (43 + 54) | `doc_id`, `text` (source has no title) |

Choose one per experiment in the `[benchmark]` section of its file in `experiments/`:

```toml
# experiments/dummy-example-fiqa.toml
[benchmark]
dataset_name = "fiqa"
```

The value must be one of the allowed names in `src/load_config.py` (`Literal[...]`); the dataset object is built in `src/orchestrate/dataset_manager.py`, and the factories live in `src/datasets/irds_datasets_entities.py`. Note the name is also used as the engine table name, so it may only contain letters, digits and underscores (`trec_covid`, not `trec-covid`). To add a dataset: factory in `irds_datasets_entities.py`, branch in `dataset_manager.py`, name in the `Literal`.

### ❗ `beir/dbpedia-entity/test`: manual download

1. Download the zip from [Google Drive](https://drive.google.com/file/d/11CyqUTz5oBY8NVGSgDILRAAG2TBvZf7n/view?usp=sharing) (original source: [BEIR](https://public.ukp.informatik.tu-darmstadt.de/thakur/BEIR/datasets/dbpedia-entity.zip), ~640 MB).
2. Place it, **still zipped** and **renamed to `source.zip`**, at exactly this path:

   ```
   data/ir_datasets/                 ← IR_DATASETS_HOME
   └── beir/
       └── dbpedia-entity/           ← no "test/" folder: dev and test share the same zip
           └── source.zip
   ```

   ```bash
   mkdir -p data/ir_datasets/beir/dbpedia-entity
   mv ~/Downloads/dbpedia-entity.zip data/ir_datasets/beir/dbpedia-entity/source.zip
   md5sum data/ir_datasets/beir/dbpedia-entity/source.zip   # c2a39eb420a3164af735795df012ac2c
   ```

3. Set `IR_DATASETS_HOME` in `.env` to the **absolute** path of that folder:

   ```
   IR_DATASETS_HOME=/absolute/path/to/deai-search-engines/data/ir_datasets
   ```

4. Load `.env` **before** importing `ir_datasets`: the variable is read once, at import time. If it is set later, `ir_datasets` ignores it and downloads the dataset again into `~/.ir_datasets`.

   ```python
   import src.constants  # loads .env (sets IR_DATASETS_HOME)
   import ir_datasets

   ds = ir_datasets.load("beir/dbpedia-entity/test")
   ```

On first use, `ir_datasets` reads the files directly from the zip and builds its cache next to it (`docs.pklz4/`, `queries.json`, `test.qrels`).

## Text analysis and search

Before it reaches the inverted index, every text (documents and queries alike) goes through the same analysis chain: **tokenizer → lowercase → stopword removal (optional) → stemmer**. The dataset schema (`TableSchema` in `src/engines/schema.py`) only says which language to analyze in (`language`) and whether to drop stopwords (`remove_stopwords`); each engine translates that into its own pieces:

| Step | Elasticsearch | Manticore | PostgreSQL |
|---|---|---|---|
| Whole chain | custom **analyzer** (`text_english`) | table options | **text search configuration** |
| Tokenizer | `standard` | `charset_table` (implicit) | `default` parser |
| Lowercase | `lowercase` filter | `charset_table` (implicit) | Snowball dictionary |
| Stopwords | `stop` filter, `_english_` list (33 words) | `stopwords='en'` (174 words) | Snowball dictionary, `english.stop` (127 words) |
| Stemmer | `porter_stem` filter (Porter) | `morphology='stem_en'` (Porter) | Snowball dictionary (Porter2) |

Notes:

- **Stopwords are kept by default** (`remove_stopwords = false`). PostgreSQL's built-in `english` configuration always drops them, so the engine creates `english_nostop`, a copy whose dictionary has no stopword list; with `remove_stopwords = true` it uses `english` as is.
- With `remove_stopwords = true`, every engine drops stopwords **before** stemming. Manticore does it after by default, so it is created with `stopwords_unstemmed='1'` (otherwise "others" stems to "other" and is dropped too). The lists themselves differ on purpose: each engine uses its own, and that is part of what the comparison measures. Manticore copies the list into the table (`stopwords_list`), so it replicates with it.
- Removing a stopword leaves a gap in the positions, in all three engines: the phrase "shoes for men" also matches "shoes with men".
- Even with the same `language`, the analysis is not identical: PostgreSQL stems with Porter2 and the others with the original Porter, and each tokenizer splits hyphenated words and apostrophes differently.

### Query types and fields

| | `keyword` | `phrase` |
|---|---|---|
| Elasticsearch | `multi_match`, `best_fields` (OR) | `multi_match`, `type: phrase` |
| Manticore | `match` (OR) | `match_phrase` |
| PostgreSQL | `plainto_tsquery` with every operator rewritten to `\|` (OR) | `phraseto_tsquery` (terms joined with `<->`, "followed by") |

A phrase must appear within a single field, with no extra words in between (slop 0).

PostgreSQL stores **one `tsvector` column per text field** (`_tsv_<field>`, generated and stored at insert time) with **one GIN index each** (`<table>_tsv_<field>_gin`), the counterpart of Elasticsearch's per-field inverted indexes. Because of that:

- A phrase can't span two fields. A single `tsvector` joined with `||` would put the last word of one field next to the first word of the next one.
- Searching any subset of fields uses the indexes: the per-field conditions are ORed and the planner combines them with a `BitmapOr`.
- The score is the best field's (like `best_fields`): `GREATEST` over the fields of `boost * ts_rank(...)`, where a field that doesn't match counts 0. `^boost` is supported.
- `index_stats` reports `gin_bytes` (all GIN indexes) and `gin_bytes_by_field`.

Tables created before this layout (with a single `_tsv` column) must be dropped and re-indexed.

## Running the benchmark

`notebooks/run_benchmark_es.py` runs the benchmark on Elasticsearch with `beir/dbpedia-entity/test` (INEX_LD queries): it indexes the corpus, runs every query, and evaluates the rankings against the dataset's relevance judgments.

Prerequisites:

1. The Elasticsearch cluster is running and healthy (see [Deploying Elasticsearch locally](#deploying-elasticsearch-locally)).
2. The dataset is in place and `IR_DATASETS_HOME` is set (see [Datasets](#datasets)).
3. `.env` in the repository root sets `ES_URL` (default: `http://localhost:9200`).

Run it from the repository root, as a module, so that `src` can be imported:

```bash
uv run python -m notebooks.run_benchmark_es
```

Settings, in the `run_benchmark(...)` call of the script:

| Setting | Meaning |
|---|---|
| `shards`, `replicas` | Layout of the index (arguments of `ElasticsearchEngine`). `shards=1, replicas=0`: each query runs on a single node. |
| `doc_limit` | Number of documents to index. `None` indexes the full corpus (4.6M docs, ~5 minutes). A limited run scores against the full qrels, so check judgment coverage when interpreting its relevance metrics. |
| `reindex` | `True` drops and re-indexes the table. `False` reuses it if it exists, to rerun only the queries. |
| `batch_size` | Documents per bulk request when indexing. |
| `k` | Number of results per query; metrics are computed on the top `k`. |
| `repetitions`, `warmup` | Measured passes over every query, after `warmup` separately recorded passes. |

Output:

- A summary: indexing time and throughput, latency (mean, p50, p95, p99) measured by the client (`client_ms_*`) and reported by Elasticsearch (`server_ms_*`), mean relevance metrics (`ndcg@10`, `p@10`, `recall@10`, `mrr`), and how many queries returned the same ranking in every repetition.
- The 10 queries with the lowest nDCG@10.
- `results/es_runs.parquet`: the notebook's successful measured requests, from `BenchmarkResult.runs`.

The orchestrator's `runs.parquet` contains every search attempt, including warm-up and failures. Warm-up repetition numbers are negative, and measured repetitions start at zero. Use `(~runs["warmup"]) & runs["success"]` to select the same rows as `BenchmarkResult.runs`. `total_hits_relation` retains the engine's exact-count (`eq`) or lower-bound (`gte`) indicator when supplied. Rankings use the dataset's document IDs in the order returned.

The summary counts expected, attempted, successful, failed, and timed-out measured requests, as well as timeouts across both phases. Each row represents one call to the engine adapter. Latency and relevance use successful measured requests. Achieved single-client queries per second divides successful measured requests by the full measured phase duration, including time spent on failures. A failed or partial request makes the execution `incomplete` after saving its results, even if later requests succeed.

`relevance.parquet` stores nDCG, precision, recall, and reciprocal rank for every successful measured query repetition. The summary averages repetitions within each query, then averages across queries with at least one successful measurement. The score definitions and full-collection judgment denominators still apply. The `ranking_stability` counts distinguish identical rankings, the same top-k membership in a different order, and different membership among queries with a successful result in every measured repetition. `deterministic_queries` keeps its existing identical-ranking count and denominator.

`judgment_coverage.parquet` stores one row per workload query, including queries without a successful search. The `judgment_coverage` summary counts queries and positive query-document pairs, the pairs whose documents were indexed, and the number of queries with and without any indexed positive judgment. Coverage is indexed positive pairs divided by all positive pairs, expressed as a percentage. A relevant document judged for multiple queries counts once for each query. The runner tracks positive document IDs while streaming the indexed documents. When it reuses an existing index, observed coverage values are `null`. Percentages are also `null` when their denominator is zero.

## Running the orchestrator

`src/orchestrate/orchestrator.py` runs a full experiment end to end: it generates a Docker Compose override from `config.toml`, starts the engine's cluster, waits until it is ready, runs the benchmark and saves the results. Run it from the repository root, as a module, so that `src` can be imported:

```bash
uv run python -m src.orchestrate.orchestrator
```

Everything is configured in `config.toml` (loaded once at import time via `src.load_config.settings`):

| Section | Setting | Meaning |
|---|---|---|
| `[experiment]` | `experiment_name` | Compose project name, per-experiment data root and results folder. In `experiments/<name>.toml` it is always the file name. |
| | `engines` | **Mandatory**, no default: list of engines to run on, e.g. `["elasticsearch", "manticoresearch"]`. The experiment runs once per engine with the same settings. Every file in `experiments/` must declare it (it is not inherited from `config.toml`). |
| `[benchmark]` | `dataset_name`, `k`, `repetitions`, `warmup`, `doc_limit`, `batch_size` | The workload, identical for every engine. Passed to `run_benchmark(...)` (see above); `dataset_name` also names the table. |
| | `remove_stopwords` | `false` (default): lowercase + stemmer only. `true`: also drop stopwords, each engine with its own built-in list (see [Text analysis and search](#text-analysis-and-search)). Saved in the results `params`. |
| `[search]` | `fields` | Fields to search, with an optional `^boost` (e.g. `["title^3", "text"]`). Omitted: every text field, equal weight. |
| | `query_type` | `"keyword"` (default): bag of words, a document matching any term can rank. `"phrase"`: the terms must appear consecutively and in order, within one field. |
| `[docker]` | `startup_timeout`, `shutdown_after_run` | Seconds to wait for the engine; whether to `compose down` at the end. |
| `[cluster]` | `nodes` | Cluster size, shared by Elasticsearch and Manticore so they always run on the same topology (PostgreSQL always runs on one node). `nodes = 1` starts a single-node cluster; `nodes = 3` the full 3-node cluster. |
| `[resources_per_node]` | `cpus`, `memory` | Docker limits for every node of either engine: CPU quota (`cpus`) and memory cap (`mem_limit`, swap disabled). |
| `[elasticsearch]` | `heap_per_node`, `shards`, `replicas` | Elasticsearch-only settings: JVM heap (keep it at most half of `memory`) and index layout. `shards` omitted: one per node. `replicas` (extra copies of each shard) is at most `nodes - 1`. |
| `[manticoresearch]` | `shards`, `replicas` | Table layout, same meaning and defaults as `[elasticsearch]` (keep them equal). Anything but `shards = 1, replicas = nodes - 1` creates a [sharded table](https://manual.manticoresearch.com/Creating_a_table/Creating_a_sharded_table/Creating_a_sharded_table) (`shards='N' rf='replicas + 1'`, writes and queries routed by Manticore Buddy). `shards = 1, replicas = nodes - 1` (one shard on every node) keeps a regular real-time table that every node holds a full copy of. |
| `[postgres]` | `maintenance_work_mem`, `max_parallel_workers_per_gather` | PostgreSQL server settings (`postgres -c name=value`): memory for the GIN index builds, and parallel workers per query (`0`: one process). Always a single node: `[cluster] nodes` applies to Elasticsearch and Manticore only, so a multi-node experiment compares them against the single-node PostgreSQL baseline. |
| | `rank_function`, `rank_normalization` | Ranking: `ts_rank` (term frequency) or `ts_rank_cd` (cover density), and the document-length normalization bit mask (`1`: divide by 1 + log(length)). |

How it works, step by step:

1. **Override generation** (`infra/generated/<experiment_name>-<engine>.override.yml`, git-ignored): per-node `cpus`/`mem_limit`, and for Elasticsearch the discovery settings (`discovery.type=single-node` for 1 node, `cluster.initial_master_nodes`/`discovery.seed_hosts` listing all nodes otherwise) and the JVM heap (`ES_JAVA_OPTS`). For Manticore, the per-node data volumes and the `MANTICORE_NODES` variable used by the `setup` service.
2. **Per-experiment data directories**: `infra/elasticsearch/data/experiments/<experiment_name>/esdataNN` (via the `ES_DATA_ROOT` variable) and `infra/manticoresearch/data/experiments/<experiment_name>/msdataNN`. A 1-node run never reuses the data directory of a 3-node run, which would crash Elasticsearch (incompatible voting configuration). The manual clusters keep using `data/manual/` (Elasticsearch) and `data/msdataNN` (Manticore).
3. **Start**: `docker compose -p <experiment_name>-<engine> up -d --wait <last-service>` — the `depends_on` chain pulls in the whole cluster. For Manticore, `docker compose run --rm setup` then creates/joins the replication cluster.
4. **Wait**: `wait_until_ready` pings the engine (`client.ping()`) until it answers or `startup_timeout` expires.
5. **Benchmark + results**: `run_benchmark(...)` runs, and `runs.parquet`, `relevance.parquet`, `judgment_coverage.parquet` and `summary.json` are saved in the execution directory `results/<experiment_name>/<engine>/<execution_id>/` — each run gets a fresh folder, nothing is overwritten.
6. **Cleanup**: closes the engine client and, if `shutdown_after_run = true`, runs `docker compose down`.

Before setup, the orchestrator creates `results/<experiment_name>/<engine>/<execution_id>/` and writes the resolved settings to `config.json`. The execution ID is a UTC timestamp with microsecond precision, for example `20261213-125309-918250`. `metadata.json` records the execution ID, experiment name, UTC timestamps, status, and any error. It starts as `running`, changes to `completed` after saving and cleanup, and records `failed` for exceptions or `incomplete` for interruptions the process can handle. An abrupt process exit can leave the record as `running`.

The metadata also captures the benchmark runner's host hardware, Python and Docker client versions, and Git state. It records configured container limits and replication under `deployment`, observed server version and selected cluster details under `engine`, and query families, workload query count, and document counts under `dataset`. These snapshots are collected outside the benchmark timers. Unavailable values are `null`. Error records contain the exception type and stack locations because raw messages can contain connection details.

### Stage timings

The stage durations in `summary.json` use `time.perf_counter()` and are stored in seconds.

| Field | Interval |
|---|---|
| `infrastructure_startup_seconds` | From preparing the Compose configuration and data directories through Docker startup, any cluster setup, and a successful engine ping. |
| `dataset_initialization_seconds` | From loading the dataset adapter through probing its document stream. For DBpedia-Entity, this builds the local document cache on first use. |
| `table_creation_seconds` | From dropping the existing table or index through creating its replacement. |
| `bulk_ingestion_seconds` | From opening the ingestion stream through acknowledgment of the final bulk batch. Includes reading and converting documents, tracking positively judged IDs, and serializing and sending requests. Documents are streamed in batches. |
| `visibility_operation_seconds` | After the final bulk acknowledgment through the explicit Elasticsearch refresh. Zero for Manticore. |
| `count_validation_seconds` | From the end of the refresh for Elasticsearch, or the final bulk acknowledgment for Manticore, through successful count validation. |
| `post_ingestion_readiness_seconds` | The sum of visibility operation time and count validation time. |
| `warmup_seconds` | All recorded warm-up passes. A disabled warm-up is zero. |
| `measured_queries_seconds` | All measured passes through recording the last attempt. The timer stops before Pandas builds the runs table. Per-query latency samples cover the adapter search call. |
| `relevance_evaluation_seconds` | From scoring successful measured rankings against the preloaded judgments through building the relevance table. |
| `infrastructure_cleanup_seconds` | From closing the engine client through Docker shutdown when enabled. |
| `benchmark_total_seconds` | From loading the workload queries and judgments through indexing, search, relevance evaluation, and judgment coverage calculation. Dataset cache preparation and the engine metadata lookup are outside this interval. |
| `experiment_total_seconds` | From entering the orchestrator through benchmark output table writes, cleanup, and summary calculation. The timestamp is taken before the final summary and metadata file writes. |

`bulk_docs_per_second` divides the indexed count by bulk ingestion time. `search_ready_docs_per_second` divides it by bulk ingestion plus `post_ingestion_readiness_seconds`. The legacy `index_seconds` and `index_docs_per_s` still cover ingestion and any explicit refresh, with their original rounding. Indexing fields are omitted when the runner reuses an existing index.

If `up --wait` fails, the orchestrator prints the last 100 lines of the failing service's logs before raising, so container crashes (e.g. a data directory with an incompatible cluster state) are visible instead of a bare timeout.

## Running a queue of experiments (`run_experiments`)

`src/orchestrate/run_experiments.py` runs several experiments sequentially (engines use fixed host ports, so they cannot run in parallel on one machine). Each experiment runs once per engine in its `engines` list, one engine after the other, with exactly the same settings. Each (experiment, engine) run is fully isolated: its own compose project, its own data directories and its own results folder.

### Defining experiments

Experiments are TOML files in `experiments/` (one file per experiment, kept in git). Each file contains **only the values that differ from the base `config.toml`**; they are deep-merged over it section by section, so you never repeat `k`, `repetitions`, etc.:

```toml
# experiments/3node.toml
[experiment]
engines = ["elasticsearch", "manticoresearch"]   # mandatory in every experiment file

[benchmark]
doc_limit = 50_000

[cluster]
nodes = 3
```

The **file name is the experiment's identifier** (source of truth). It is used as the CLI name, the compose project name, the data directory name and the results folder name. If a file declares `experiment_name` and it does not match the file name, that experiment is skipped with an error explaining how to fix it (rename the file, or remove/fix `experiment_name`).

### Running

From the repository root:

```bash
uv run python -m src.orchestrate.run_experiments                 # DEFAULT: all pending experiments
uv run python -m src.orchestrate.run_experiments 3node           # only this one (all its engines)
uv run python -m src.orchestrate.run_experiments 1node 3node
uv run python -m src.orchestrate.run_experiments --force         # re-run even if results exist
uv run python -m src.orchestrate.run_experiments --dry-run       # show what would run, run nothing
```

**Default behavior:** with no experiment names, it runs **every (experiment, engine) pair in `experiments/` that does not have a completed execution yet** — a run is considered done when `results/<experiment_name>/<engine>/` has an execution whose `metadata.json` says `completed` (older folders without `metadata.json` count as completed if they hold `summary.json`, `runs.parquet` and `relevance.parquet`). Folders marked `running`, `failed` or `incomplete` don't count, so if one engine of an experiment failed, only that engine runs again. Already-executed runs are skipped (with a log line saying where their results are); `--force` disables the skipping and re-runs everything selected, logging that previous results exist (they are not deleted: each run writes a new timestamped folder under `results/<experiment_name>/<engine>/`).

Use `--experiments-dir` to choose where to read experiment TOMLs (default `experiments/`). Use `--results-dir` to choose where the queue reads and writes executions (default `results/`).

Use `--dry-run` before a real run to check the queue without starting any Docker container:

```
Would run (pending):
  - 3node [elasticsearch]
  - 3node [manticoresearch]
Would skip (already have results):
  - 1node [elasticsearch]  (results/1node/elasticsearch/20261213-114950)
```

### Output

At the end of a run it prints: a comparison table of the executed runs (experiment, engine, ndcg@10, p@10, recall@10, mrr, latency mean/p99, read from each `summary.json`), the experiments that were **not executed** (with the reason and a fix hint, e.g. a file/`experiment_name` mismatch, a missing `engines`, or a failed run — one failure does not stop the queue), and the experiments **already executed** that were skipped (with the path to their latest results).
