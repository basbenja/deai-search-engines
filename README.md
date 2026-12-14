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
| `doc_limit` | Number of documents to index. `None` indexes the full corpus (4.6M docs, ~5 minutes). A small value (e.g. `50_000`) only checks that the pipeline works: most relevant documents are missing, so relevance metrics are meaningless. |
| `reindex` | `True` drops and re-indexes the table. `False` reuses it if it exists, to rerun only the queries. |
| `batch_size` | Documents per bulk request when indexing. |
| `k` | Number of results per query; metrics are computed on the top `k`. |
| `repetitions`, `warmup` | Timed runs of every query, after `warmup` untimed runs. |

Output:

- A summary: indexing time and throughput, latency (mean, p50, p95, p99) measured by the client (`client_ms_*`) and reported by Elasticsearch (`server_ms_*`), mean relevance metrics (`ndcg@10`, `p@10`, `recall@10`, `mrr`), and how many queries returned the same ranking in every repetition.
- The 10 queries with the lowest nDCG@10.
- `results/es_runs.parquet`: one row per query and repetition, with both latencies and the ranked doc ids.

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
| `[benchmark]` | `dataset_name`, `k`, `repetitions`, `warmup`, `doc_limit`, `batch_size` | The workload, identical for both engines. Passed to `run_benchmark(...)` (see above); `dataset_name` also names the table. |
| `[docker]` | `startup_timeout`, `shutdown_after_run` | Seconds to wait for the engine; whether to `compose down` at the end. |
| `[cluster]` | `nodes` | Cluster size, shared by both engines so they always run on the same topology. `nodes = 1` starts a single-node cluster; `nodes = 3` the full 3-node cluster. |
| `[resources_per_node]` | `cpus`, `memory` | Docker limits for every node of either engine: CPU quota (`cpus`) and memory cap (`mem_limit`, swap disabled). |
| `[elasticsearch]` | `heap_per_node`, `shards`, `replicas` | Elasticsearch-only settings: JVM heap (keep it at most half of `memory`) and index layout. `replicas` is at most `nodes - 1`; `nodes - 1` mirrors Manticore, where every node holds a full copy. |

How it works, step by step:

1. **Override generation** (`infra/generated/<experiment_name>-<engine>.override.yml`, git-ignored): per-node `cpus`/`mem_limit`, and for Elasticsearch the discovery settings (`discovery.type=single-node` for 1 node, `cluster.initial_master_nodes`/`discovery.seed_hosts` listing all nodes otherwise) and the JVM heap (`ES_JAVA_OPTS`). For Manticore, the per-node data volumes and the `MANTICORE_NODES` variable used by the `setup` service.
2. **Per-experiment data directories**: `infra/elasticsearch/data/experiments/<experiment_name>/esdataNN` (via the `ES_DATA_ROOT` variable) and `infra/manticoresearch/data/experiments/<experiment_name>/msdataNN`. A 1-node run never reuses the data directory of a 3-node run, which would crash Elasticsearch (incompatible voting configuration). The manual clusters keep using `data/manual/` (Elasticsearch) and `data/msdataNN` (Manticore).
3. **Start**: `docker compose -p <experiment_name>-<engine> up -d --wait <last-service>` — the `depends_on` chain pulls in the whole cluster. For Manticore, `docker compose run --rm setup` then creates/joins the replication cluster.
4. **Wait**: `wait_until_ready` pings the engine (`client.ping()`) until it answers or `startup_timeout` expires.
5. **Benchmark + results**: `run_benchmark(...)` runs, and everything is saved under `results/<experiment_name>/<engine>/<timestamp>/` (`runs.parquet`, `relevance.parquet`, `summary.json`) — each run gets a fresh folder, nothing is overwritten.
6. **Cleanup**: closes the engine client and, if `shutdown_after_run = true`, runs `docker compose down`.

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

**Default behavior:** with no experiment names, it runs **every (experiment, engine) pair in `experiments/` that does not have results yet** — a run is considered done when `results/<experiment_name>/<engine>/` has at least one timestamped folder. So if one engine of an experiment failed, only that engine runs again. Already-executed runs are skipped (with a log line saying where their results are); `--force` disables the skipping and re-runs everything selected, logging that previous results exist (they are not deleted: each run writes a new timestamped folder under `results/<experiment_name>/<engine>/`).

Other options: `--experiments-dir` (default `experiments/`), `--results-dir` (default `results/`).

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
