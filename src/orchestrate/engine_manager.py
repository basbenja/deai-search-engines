import time
import yaml
from pathlib import Path
from logging import getLogger

logger = getLogger(__name__)

def wait_until_ready(client, timeout=120, interval=2):
    start_time = time.monotonic()
    while time.monotonic() - start_time < timeout:
        try:
            if client.ping():
                logger.info(f"{client.name} is ready!")
                return
        except Exception as e:
            logger.warning(f"ping failed: {e}")

        logger.info("Waiting for engine to be ready...")
        time.sleep(interval)
    raise TimeoutError(
        f"{client.name} did not become ready within {timeout} seconds"
    )

def generate_elasticsearch_override(
    nodes,
    resources,
    heap,
    experiment_name,
    output_dir="infra/generated",
):
    """nodes: cluster size; resources: per-node cpus/memory; heap: JVM heap per node."""
    services = {}

    # Identify active nodes
    active_nodes = [
        f"es0{i}" for i in range(1, nodes + 1)
    ]

    # Configure cluster discovery
    if nodes == 1:
        discovery_config = {
            "discovery.type": "single-node",
            "cluster.initial_master_nodes": None,
            "discovery.seed_hosts": None,
        }
    else:
        nodes_string = ",".join(active_nodes)

        discovery_config = {
            "cluster.initial_master_nodes": nodes_string,
            "discovery.seed_hosts": nodes_string,
        }

    # Configure resources and environment for each active node
    for node in active_nodes:
        services[node] = {
            "cpus": resources.cpus,
            "mem_limit": resources.memory,
            # memswap_limit == mem_limit -> 0 bytes of swap for the container
            "memswap_limit": resources.memory,
            "environment": {
                "ES_JAVA_OPTS": f"-Xms{heap} -Xmx{heap}",
                **discovery_config,
            },
        }

    override_config = {"services": services}

    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    override_file = (
        output_path / f"{experiment_name}-elasticsearch.override.yml"
    )

    with open(override_file, "w") as file:
        yaml.safe_dump(
            override_config,
            file,
            sort_keys=False,
        )

    return str(override_file.resolve())


def generate_manticore_override(
    nodes,
    resources,
    experiment_name,
    output_dir="infra/generated",
):
    """nodes: cluster size; resources: per-node cpus/memory."""
    if nodes not in (1, 2, 3):
        raise ValueError("Manticore supports 1 to 3 nodes")

    services = {}

    active_nodes = [
        f"manticore0{i}"
        for i in range(1, nodes + 1)
    ]

    # Independent data directory for this experiment
    data_root = (
        Path("infra/manticoresearch/data/experiments")
        / experiment_name
    ).resolve()

    # Configure active Manticore nodes
    for i, node in enumerate(active_nodes, start=1):
        services[node] = {
            "cpus": resources.cpus,
            "mem_limit": resources.memory,
            # memswap_limit == mem_limit -> 0 bytes of swap for the container
            "memswap_limit": resources.memory,
            "volumes": [
                f"{data_root}/msdata0{i}:/var/lib/manticore"
            ],
        }

    # Configure the setup service with the additional nodes
    additional_nodes = " ".join(active_nodes[1:])

    services["setup"] = {
        "environment": {
            "MANTICORE_NODES": additional_nodes
        }
    }

    override_config = {
        "services": services
    }

    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    override_file = (
        output_path / f"{experiment_name}-manticoresearch.override.yml"
    )

    with open(override_file, "w") as file:
        yaml.safe_dump(
            override_config,
            file,
            sort_keys=False,
        )

    return str(override_file.resolve())
