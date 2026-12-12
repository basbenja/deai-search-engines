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