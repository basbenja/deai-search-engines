import logging
import os
import shutil
import subprocess
import time

from pathlib import Path

from dotenv import load_dotenv

from src.benchmark.metadata import observed_engine_metadata
from src.benchmark.results import record_execution, save_results, save_summary
from src.benchmark.runner import run_benchmark
from src.constants import MANTICORE_CLUSTER
from src.engines.elasticsearch import ElasticsearchEngine
from src.engines.manticoresearch import ManticoreEngine
from src.engines.postgres import PostgresEngine
from src.load_config import Settings, load_settings
from src.orchestrate.dataset_manager import load_dataset
from src.orchestrate.docker_manager import DockerManager
from src.orchestrate.engine_manager import (
    generate_elasticsearch_override,
    generate_manticore_override,
    generate_postgres_override,
    wait_until_ready,
)

from src.orchestrate.memory_sampler import sample_memory

logger = logging.getLogger(__name__)

def _get_client(engine_name: str, config):
    logger.info(f"Getting client for engine: {engine_name}")
    if engine_name == "elasticsearch":
        shards = config.elasticsearch.shards
        replicas = config.elasticsearch.replicas
        return ElasticsearchEngine(shards=shards, replicas=replicas)
    elif engine_name == "manticoresearch":
        # Same rule as the setup step in run_experiment: replicate only with
        # more than one node. With one, the cluster only adds write overhead.
        nodes = config.cluster.nodes
        cluster = MANTICORE_CLUSTER if nodes > 1 else None
        layout = config.manticoresearch
        if layout.one_shard_on_every_node(nodes):
            return ManticoreEngine(cluster=cluster)
        return ManticoreEngine(cluster=cluster, shards=layout.shards, replicas=layout.replicas)
    elif engine_name == "postgres":
        return PostgresEngine(
            rank_function=config.postgres.rank_function,
            rank_normalization=config.postgres.rank_normalization,
        )
    else:
        raise ValueError(
            f"Unsupported engine: {engine_name}. Supported engines are: elasticsearch, manticoresearch, postgres"
        )


def _get_compose_file(engine_name: str) -> str:

    compose_files = {
        "elasticsearch": "infra/elasticsearch/docker-compose.yml",
        "manticoresearch": "infra/manticoresearch/docker-compose.yml",
        "postgres": "infra/postgres/docker-compose.yml",
    }

    if engine_name not in compose_files:
        raise ValueError(f"Unsupported engine: {engine_name}")

    return compose_files[engine_name]


def _generate_override(engine, config):
    output_dir = "infra/generated"

    if engine == "elasticsearch":
        return generate_elasticsearch_override(
            nodes=config.cluster.nodes,
            resources=config.resources_per_node,
            heap=config.elasticsearch.heap_per_node,
            experiment_name=config.experiment.experiment_name,
            output_dir=output_dir,
        )

    elif engine == "manticoresearch":
        return generate_manticore_override(
            nodes=config.cluster.nodes,
            resources=config.resources_per_node,
            experiment_name=config.experiment.experiment_name,
            output_dir=output_dir,
        )

    elif engine == "postgres":
        return generate_postgres_override(
            resources=config.resources_per_node,
            settings=config.postgres,
            experiment_name=config.experiment.experiment_name,
            output_dir=output_dir,
        )

    else:
        raise ValueError(f"Unsupported engine: {engine}")


def _prepare_data_directories(engine, config):

    # Each experiment gets its own data root, so runs with different node
    # counts never reuse a data directory with an incompatible cluster state.
    env: dict[str, str] = {}
    if engine == "elasticsearch":
        data_root = f"experiments/{config.experiment.experiment_name}"
        for i in range(1, config.cluster.nodes + 1):
            Path(f"infra/elasticsearch/data/{data_root}/esdata0{i}").mkdir(
                parents=True, exist_ok=True
            )
        env["ES_DATA_ROOT"] = data_root

    elif engine == "manticoresearch":
        # Same per-experiment data dirs as the ES branch: the generated
        # override mounts these, and they must not be created by Docker as root.
        data_root = (
            Path("infra/manticoresearch/data/experiments")
            / config.experiment.experiment_name
        )
        for i in range(1, config.cluster.nodes + 1):
            (data_root / f"msdata0{i}").mkdir(parents=True, exist_ok=True)

    elif engine == "postgres":
        # The compose file mounts ./data/${PG_DATA_ROOT}/pgdata01. Created here
        # so Docker doesn't create it as root: the container runs as this user
        # (HOST_UID/HOST_GID) and must be able to write to it.
        data_root = f"experiments/{config.experiment.experiment_name}"
        Path(f"infra/postgres/data/{data_root}/pgdata01").mkdir(parents=True, exist_ok=True)
        env["PG_DATA_ROOT"] = data_root
        # Bash's $UID is not exported, so the compose file can't read it
        env["HOST_UID"] = str(os.getuid())
        env["HOST_GID"] = str(os.getgid())

    return env

def _delete_data_directory(engine, config):
    """Delete infra/<engine>/data/experiments/<experiment_name>. Containers must be stopped."""
    engine_dirs = {
        "elasticsearch": "elasticsearch",
        "manticoresearch": "manticoresearch",
        "postgres": "postgres",
    }
    experiments_dir = Path("infra") / engine_dirs[engine] / "data" / "experiments"
    data_dir = experiments_dir / config.experiment.experiment_name
    if not data_dir.exists():
        return
    try:
        shutil.rmtree(data_dir)
    except PermissionError:
        # Files written by a container user other than ours (Manticore runs as
        # UID 999): delete them from a container, which runs as root.
        subprocess.run(
            [
                "docker", "run", "--rm",
                "-v", f"{experiments_dir.resolve()}:/experiments",
                "alpine", "rm", "-rf", f"/experiments/{data_dir.name}",
            ],
            check=True,
            capture_output=True,
        )
    logger.info(f"Deleted data directory {data_dir}")


def _get_service_name(engine, config):
    if engine == "elasticsearch":
        return f"es0{config.cluster.nodes}"
    elif engine == "manticoresearch":
        return f"manticore0{config.cluster.nodes}"
    elif engine == "postgres":
        return "postgres01"


# This already coordinates setup, the workload, persistence, and cleanup.
# Keep benchmark logic in the runner, adapters, or persistence helpers.
# A small refactor may be worthwhile if the lifecycle grows.
def run_experiment(
    config: Settings,
    engine: str,
    results_dir: str | Path = "results"
) -> Path:
    experiment_start = time.perf_counter()
    metadata = {}
    with record_execution(config, Path(results_dir), engine=engine, metadata=metadata) as out_dir:
        startup_start = time.perf_counter()
        base_compose_file = _get_compose_file(engine)
        override_file = _generate_override(engine, config)
        env = _prepare_data_directories(engine, config)
        service_name = _get_service_name(engine, config)

        docker = DockerManager(
            compose_file=base_compose_file,
            # One compose project per (experiment, engine)
            project_name=f"{config.experiment.experiment_name}-{engine}",
            override_file=override_file,
            env=env,
        )
        cleanup_start = None
        try:
            # ES startup can take minutes under CPU/memory contention; the
            # compose --wait timeout must cover the worst case, not the average.
            docker.start(service_name=service_name, timeout=config.docker.startup_timeout)
            # The replication cluster only makes sense with more than one node.
            # With one, it only adds overhead to every write (~10% slower bulk
            # inserts, measured), which Elasticsearch with replicas = 0 doesn't pay.
            if engine == "manticoresearch" and config.cluster.nodes > 1:
                docker.run_setup()

            with _get_client(engine, config) as client:
                wait_until_ready(
                    client,
                    timeout=config.docker.startup_timeout,
                )
                startup_seconds = time.perf_counter() - startup_start

                manticore_cluster = None
                if isinstance(client, ManticoreEngine):
                    manticore_cluster = client.cluster
                    metadata["deployment"]["manticore_replication"] = {
                        "enabled": manticore_cluster is not None,
                        "cluster_name": manticore_cluster,
                    }
                dataset_start = time.perf_counter()
                dataset = load_dataset(config)
                dataset.prepare_for_indexing()
                dataset_seconds = time.perf_counter() - dataset_start
                # Local import: ir_datasets must only be imported after
                # src.constants has loaded .env, otherwise it captures
                # ~/.ir_datasets as its home (see src/datasets/irds.py).
                import ir_datasets
                metadata["dataset"].update(
                    identifier=dataset.name,
                    query_families=getattr(dataset, "query_prefixes", None),
                    query_sources=getattr(dataset, "query_sources", None),
                    ir_datasets_version=ir_datasets.__version__,
                )

                def record_query_count(count: int) -> None:
                    metadata["dataset"]["query_count"] = count

                service_prefix = {
                    "elasticsearch": "es", "manticoresearch": "manticore", "postgres": "postgres",
                }[engine]
                services = [
                    f"{service_prefix}{i:02}" for i in range(1, config.nodes_for(engine) + 1)
                ]
                with sample_memory(
                    docker, services, out_dir / "memory.csv", config.docker.sample_memory,
                ) as memory:
                    result = run_benchmark(
                        engine=client,
                        dataset=dataset,
                        table=config.benchmark.dataset_name,
                        k=config.benchmark.k,
                        repetitions=config.benchmark.repetitions,
                        warmup=config.benchmark.warmup,
                        reindex=True,
                        doc_limit=config.benchmark.doc_limit,
                        batch_size=config.benchmark.batch_size,
                        fields=config.search.fields,
                        query_type=config.search.query_type,
                        remove_stopwords=config.benchmark.remove_stopwords,
                        prepare_dataset=False,
                        on_query_count=record_query_count,
                    )

                metadata["engine"] = observed_engine_metadata(result, manticore_cluster)
                metadata["dataset"].update(
                    identifier=result.dataset,
                    indexed_documents=result.indexing.docs if result.indexing is not None else None,
                )
                if not result.queries_complete:
                    metadata.update(
                        status="incomplete",
                        error={"type": "IncompleteQueryWorkload"},
                    )
                    logger.warning(
                        "Incomplete query workload for %s [%s]. See runs.parquet in %s.",
                        config.experiment.experiment_name, engine, out_dir,
                    )
                save_results(result, out_dir, include_summary=False)
                cleanup_start = time.perf_counter()
        finally:
            try:
                if config.docker.shutdown_after_run:
                    docker.stop()
                    # cleanup_start is set only when the run completed: a failed
                    # run keeps its data for inspection.
                    if config.docker.delete_data_after_run and cleanup_start is not None:
                        _delete_data_directory(engine, config)
            finally:
                if cleanup_start is not None:
                    cleanup_seconds = time.perf_counter() - cleanup_start
                    summary = result.summary()
                    summary.update(
                        infrastructure_startup_seconds=startup_seconds,
                        dataset_initialization_seconds=dataset_seconds,
                        infrastructure_cleanup_seconds=cleanup_seconds,
                        experiment_total_seconds=time.perf_counter() - experiment_start,
                    )
                    if memory:
                        summary["container_memory"] = memory
                    save_summary(summary, out_dir)

    logger.info(f"Results saved to {out_dir.resolve()}")
    return out_dir


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    load_dotenv(override=True)
    config = load_settings()
    for engine in config.experiment.engines:
        run_experiment(config, engine)
