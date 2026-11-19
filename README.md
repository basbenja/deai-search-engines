# Comparing Search Engines: Elasticsearch vs. Manticore Search

## Deploying Elasticsearch locally

A 3-node cluster (`es01`, `es02`, `es03`) plus Kibana, defined in `elasticsearch/docker-compose.yml`. Settings such as the stack version, ports and memory limit come from `elasticsearch/.env`.

```bash
cd elasticsearch
docker compose up -d
docker compose down
```

### Permissions on `./data`

The nodes store data in bind-mounted folders under `./data`. If a folder is missing, Docker creates it owned by `root` with mode `755`. Elasticsearch runs as UID 1000, so it cannot write there, and every node fails at startup:

```
java.lang.IllegalStateException: failed to obtain node locks, tried [/usr/share/elasticsearch/data]
Caused by: java.nio.file.AccessDeniedException: /usr/share/elasticsearch/data/node.lock
```

Kibana waits for the nodes to be healthy, so it never starts. To fix it, give the folders to UID 1000 before starting:

```bash
docker compose down
mkdir -p data/esdata01 data/esdata02 data/esdata03 data/kibanadata
sudo chown -R 1000:0 data
docker compose up -d
```

If a node then fails with `vm.max_map_count [65530] is too low`, raise the limit on the host:

```bash
sudo sysctl -w vm.max_map_count=262144
```

### References

- https://www.elastic.co/docs/deploy-manage/deploy/self-managed/install-elasticsearch-docker-compose
- https://www.elastic.co/docs/solutions/search/set-up/connect-with-an-sdk
- https://www.elastic.co/docs/reference/elasticsearch/clients/python

## Deploying Manticore Search locally

A 3-node [replication cluster](https://manual.manticoresearch.com/Creating_a_cluster/Setting_up_replication/Setting_up_replication) named `deai`, defined in `manticoresearch/docker-compose.yml`. Only `manticore01` is published to the host: `9306` (MySQL protocol) and `9308` (HTTP/JSON API). There is no authentication.

```bash
cd manticoresearch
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

### Version

The image is pinned to `25.0.0`. On `29.9.0`, a node started alone with `--new-cluster` fails with `failed to fetch donor user from any node`, even with authentication disabled. Since v27, the bootstrap node fetches the cluster user from a running peer ([discussion #4948](https://github.com/manticoresoftware/manticoresearch/discussions/4948)), and the manual does not mention this.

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