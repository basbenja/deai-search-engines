import json
import logging

from datetime import datetime
from dotenv import load_dotenv
from pathlib import Path

from src.benchmark.runner import run_benchmark
from src.engines.elasticsearch import ElasticsearchEngine
from src.engines.manticoresearch import ManticoreEngine
from src.load_config import load_settings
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

    else:
        raise ValueError(f"Unsupported engine: {engine}")


def _save_results(result, config, engine) -> Path:
    """Save runs, relevance and summary under results/<experiment>/<engine>/<timestamp>/.

    A fresh timestamped directory per run, so repeated experiments never
    overwrite each other.
    """
    safe_name = "".join(
        c if c.isalnum() or c in "-_" else "_" for c in config.experiment.experiment_name
    )
    out_dir = Path("results") / safe_name / engine / datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)

    result.runs.to_parquet(out_dir / "runs.parquet")
    result.relevance.to_parquet(out_dir / "relevance.parquet")
    (out_dir / "summary.json").write_text(
        json.dumps(result.summary(), indent=2, default=str)
    )
    logger.info(f"Results saved to {out_dir.resolve()}")
    return out_dir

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

    return env

def _get_service_name(engine, config):
    if engine == "elasticsearch":
        return f"es0{config.cluster.nodes}"
    elif engine == "manticoresearch":
        return f"manticore0{config.cluster.nodes}"


def run_experiment(config, engine):
    """Run the experiment on one engine (one of config.experiment.engines)."""
    # 1. Config is loaded and validated by the caller (src.load_config.load_settings)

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

    client = None
    try:
        # 4. Start engine
        docker.start(service_name=service_name)
        if engine == "manticoresearch":
            docker.run_setup()

        client = _get_client(engine, config)
        # Wait until the engine is ready
        wait_until_ready(
            client,
            timeout=config.docker.startup_timeout,
        )
        dataset = load_dataset(config)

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
        )

        _save_results(result, config, engine)

    finally:
        # 9. Cleanup
        if client is not None:
            client.close()

        if config.docker.shutdown_after_run:
            docker.stop()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    load_dotenv(override=True)
    config = load_settings()
    for engine in config.experiment.engines:
        run_experiment(config, engine)
