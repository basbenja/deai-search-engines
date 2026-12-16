"""Collect one metadata snapshot for a benchmark execution."""

import os
import platform
import subprocess

from pathlib import Path

from src.benchmark.runner import BenchmarkResult
from src.load_config import Settings


def _command_output(*args: str) -> str | None:
    try:
        return subprocess.run(
            args, capture_output=True, text=True, errors="replace", check=True, timeout=5
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _linux_cpu_info() -> tuple[str | None, int | None]:
    try:
        contents = Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None

    processors = []
    model = None
    for block in contents.strip().split("\n\n"):
        fields = {
            key.strip(): value.strip()
            for key, _, value in (line.partition(":") for line in block.splitlines())
        }
        model = model or fields.get("model name") or fields.get("Hardware")
        if "processor" in fields:
            processors.append((fields.get("physical id"), fields.get("core id")))

    cores = None
    if processors and all(package is not None and core is not None for package, core in processors):
        cores = len(set(processors))
    return model, cores


def _sysctl_int(name: str) -> int | None:
    try:
        value = int(_command_output("sysctl", "-n", name) or "")
    except ValueError:
        return None
    return value if value > 0 else None


def _total_ram_bytes() -> int | None:
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        return None
    return pages * page_size if pages > 0 and page_size > 0 else None


def host_metadata() -> dict:
    system = platform.system()
    operating_system = system or None
    model, physical_cores = None, None
    ram = _total_ram_bytes()
    if system == "Linux":
        model, physical_cores = _linux_cpu_info()
        try:
            operating_system = platform.freedesktop_os_release().get("PRETTY_NAME") or system
        except OSError:
            pass
    elif system == "Darwin":
        model = _command_output("sysctl", "-n", "machdep.cpu.brand_string")
        physical_cores = _sysctl_int("hw.physicalcpu")
        ram = ram or _sysctl_int("hw.memsize")

    return {
        "cpu_model": model or platform.processor() or None,
        "logical_cpus": os.cpu_count(),
        "physical_cores": physical_cores,
        "total_ram_bytes": ram,
        "operating_system": operating_system,
        "kernel_version": platform.release() or None,
        "architecture": platform.machine() or None,
    }


def execution_environment() -> dict:
    commit = _command_output("git", "rev-parse", "--verify", "HEAD")
    status = _command_output(
        "git", "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"
    )
    return {
        "python_version": platform.python_version(),
        "docker_version": _command_output("docker", "--version") or None,
        "git_commit": commit or None,
        "git_dirty": bool(status) if status is not None else None,
    }


def deployment_metadata(config: Settings, engine: str) -> dict:
    return {
        "configured_nodes": config.nodes_for(engine),
        "configured_cpus_per_node": config.resources_per_node.cpus,
        "configured_memory_per_node": config.resources_per_node.memory,
        "elasticsearch_jvm_heap_per_node": config.elasticsearch.heap_per_node if engine == "elasticsearch" else None,
        "elasticsearch_shards": config.elasticsearch.shards if engine == "elasticsearch" else None,
        "elasticsearch_replicas": config.elasticsearch.replicas if engine == "elasticsearch" else None,
        "manticore_shards": config.manticoresearch.shards if engine == "manticoresearch" else None,
        "manticore_replicas": config.manticoresearch.replicas if engine == "manticoresearch" else None,
        "manticore_sharded_table": (
            not config.manticoresearch.one_shard_on_every_node(config.cluster.nodes)
            if engine == "manticoresearch" else None
        ),
        "manticore_replication": None,
        "postgres_settings": config.postgres.model_dump() if engine == "postgres" else None,
    }


def observed_engine_metadata(result: "BenchmarkResult", manticore_cluster: str | None) -> dict:
    """Keep the useful version and cluster fields from the existing info call."""
    info = result.engine_info
    observed = {"name": result.engine, "version": None, "info": None}
    if not info:
        return observed

    if result.engine == "elasticsearch":
        version = info.get("version")
        version = version if isinstance(version, dict) else {}
        observed["version"] = version.get("number")
        observed["info"] = {
            "cluster_name": info.get("cluster_name"),
            "cluster_uuid": info.get("cluster_uuid"),
            "build_hash": version.get("build_hash"),
            "lucene_version": version.get("lucene_version"),
        }
    elif result.engine == "manticoresearch":
        observed["version"] = info.get("version")
        if manticore_cluster is not None:
            prefix = f"cluster_{manticore_cluster}_"
            observed["info"] = {
                key: info.get(prefix + key)
                for key in ("status", "size", "node_state", "protocol_version", "indexes_count")
            }
    elif result.engine == "postgres":
        observed["version"] = info.get("version")
        # Settings as the server reports them (pg_settings), not as configured
        observed["info"] = {
            "settings": info.get("settings"),
            "rank_function": info.get("rank_function"),
            "rank_normalization": info.get("rank_normalization"),
        }
    return observed
