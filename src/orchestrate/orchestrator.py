import logging

from pathlib import Path

from dotenv import load_dotenv

from src.benchmark.metadata import observed_engine_metadata
from src.benchmark.results import record_execution, save_results
from src.benchmark.runner import run_benchmark
from src.engines.elasticsearch import ElasticsearchEngine
from src.engines.manticoresearch import ManticoreEngine
from src.load_config import Settings, load_settings
from src.orchestrate.dataset_manager import load_dataset
from src.orchestrate.docker_manager import DockerManager
from src.orchestrate.engine_manager import (
    generate_elasticsearch_override,
    generate_manticore_override,
    wait_until_ready,
)

logger = logging.getLogger(__name__)

def _get_client(engine_name: str, config):
    logger.info(f"Getting client for engine: {engine_name}")
    if engine_name == "elasticsearch":
        shards = config.elasticsearch.shards
        replicas = config.elasticsearch.replicas
        return ElasticsearchEngine(shards=shards, replicas=replicas)
    elif engine_name == "manticoresearch":
        return ManticoreEngine()
    else:
        raise ValueError(
            f"Unsupported engine: {engine_name}. Supported engines are: elasticsearch, manticoresearch"
        )


def _get_compose_file(engine_name: str) -> str:

    compose_files = {
        "elasticsearch": "infra/elasticsearch/docker-compose.yml",
        "manticoresearch": "infra/manticoresearch/docker-compose.yml",
    }

    if engine_name not in compose_files:
        raise ValueError(f"Unsupported engine: {engine_name}")

    return compose_files[engine_name]


def _generate_override(engine, config):
    output_dir = "infra/generated"

    if engine == "elasticsearch":
        return generate_elasticsearch_override(
            config.elasticsearch,
            experiment_name=config.runner.experiment_name,
            output_dir=output_dir,
        )

    elif engine == "manticoresearch":
        return generate_manticore_override(
            config.manticoresearch,
            experiment_name=config.runner.experiment_name,
            output_dir=output_dir,
        )

    else:
        raise ValueError(f"Unsupported engine: {engine}")


def _prepare_data_directories(engine, config):

    # Each experiment gets its own data root, so runs with different node
    # counts never reuse a data directory with an incompatible cluster state.
    env: dict[str, str] = {}
    if engine == "elasticsearch":
        data_root = f"experiments/{config.runner.experiment_name}"
        for i in range(1, config.elasticsearch.nodes + 1):
            Path(f"infra/elasticsearch/data/{data_root}/esdata0{i}").mkdir(
                parents=True, exist_ok=True
            )
        env["ES_DATA_ROOT"] = data_root

    elif engine == "manticoresearch":
        # Same per-experiment data dirs as the ES branch: the generated
        # override mounts these, and they must not be created by Docker as root.
        data_root = (
            Path("infra/manticoresearch/data/experiments")
            / config.runner.experiment_name
        )
        for i in range(1, config.manticoresearch.nodes + 1):
            (data_root / f"msdata0{i}").mkdir(parents=True, exist_ok=True)

    return env

def _get_service_name(engine, config):
    if engine == "elasticsearch":
        return f"es0{config.elasticsearch.nodes}"
    elif engine == "manticoresearch":
        return f"manticore0{config.manticoresearch.nodes}"


def run_experiment(config: Settings, results_dir: str | Path = "results") -> Path:
    metadata = {}
    with record_execution(config, Path(results_dir), metadata=metadata) as out_dir:
        engine = config.runner.engine
        base_compose_file = _get_compose_file(engine)
        override_file = _generate_override(engine, config)
        env = _prepare_data_directories(engine, config)
        service_name = _get_service_name(engine, config)

        docker = DockerManager(
            compose_file=base_compose_file,
            project_name=config.runner.experiment_name,
            override_file=override_file,
            env=env,
        )
        try:
            docker.start(service_name=service_name)
            if engine == "manticoresearch":
                docker.run_setup()

            with _get_client(engine, config) as client:
                manticore_cluster = None
                if isinstance(client, ManticoreEngine):
                    manticore_cluster = client.cluster
                    metadata["deployment"]["manticore_replication"] = {
                        "enabled": manticore_cluster is not None,
                        "cluster_name": manticore_cluster,
                    }
                wait_until_ready(
                    client,
                    timeout=config.docker.startup_timeout,
                )
                dataset = load_dataset(config)
                metadata["dataset"].update(
                    identifier=dataset.name,
                    query_families=getattr(dataset, "query_prefixes", None),
                )

                result = run_benchmark(
                    engine=client,
                    dataset=dataset,
                    table=config.runner.dataset_name,
                    k=config.runner.k,
                    repetitions=config.runner.repetitions,
                    warmup=config.runner.warmup,
                    reindex=True,
                    doc_limit=config.runner.doc_limit,
                    batch_size=config.runner.batch_size,
                )

                metadata["engine"] = observed_engine_metadata(result, manticore_cluster)
                metadata["dataset"].update(
                    identifier=result.dataset,
                    query_count=len(result.relevance),
                    indexed_documents=result.indexing.docs if result.indexing is not None else None,
                )
                save_results(result, out_dir)
        finally:
            if config.docker.shutdown_after_run:
                docker.stop()

    logger.info(f"Results saved to {out_dir.resolve()}")
    return out_dir


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    load_dotenv(override=True)
    run_experiment(load_settings())
