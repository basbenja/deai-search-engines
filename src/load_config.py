import tomllib
from pathlib import Path
from typing import Literal
from pydantic import BaseModel


# 1. Define a BaseModel class for each [section] of config.toml
class RunnerConfig(BaseModel):
    experiment_name: str = "base_experiment"
    engine: Literal["elasticsearch", "manticoresearch"] = "elasticsearch"

    # Every time a new dataset is made available should be added to the list of Literals
    dataset_name: Literal["dbpedia"] = "dbpedia"
    k: int = 10
    repetitions: int = 5
    warmup: int = 1
    doc_limit: int = 50_000
    batch_size: int = 5000


class ResourcesConfig(BaseModel):
    cpus: int = 2
    memory: str = "2g"


class DockerConfig(BaseModel):
    compose_file: str = "docker-compose.yml"
    startup_timeout: int = 120
    shutdown_after_run: bool = True


class ElasticSearchConfig(BaseModel):
    nodes: Literal[1, 2, 3] = 1
    cpus_per_node: int = 1.0
    memory_per_node: str = "1g"
    heap_per_node: str = "512m"
    shards: int = 1
    replicas: int = 0


class ManticoreSearchConfig(BaseModel):
    nodes: Literal[1, 2, 3] = 1
    cpus_per_node: int = 1.0
    memory_per_node: str = "1g"
    heap_per_node: str = "512m"


# 2. Define the main class that groups all the sections
class Settings(BaseModel):
    runner: RunnerConfig
    resources: ResourcesConfig
    docker: DockerConfig
    elasticsearch: ElasticSearchConfig
    manticoresearch: ManticoreSearchConfig

    @classmethod
    def load(cls, toml_path: str | Path = "config.toml") -> "Settings":
        """Reads the TOML file in binary mode and validates the structure with Pydantic."""
        path = Path(toml_path)
        if not path.exists():
            raise FileNotFoundError(f"Config file not found at: {path.resolve()}")

        # IMPORTANT: tomllib always requires opening the file in binary mode ("rb")
        with open(path, "rb") as f:
            raw_data = tomllib.load(f)

        return cls.model_validate(raw_data)


# 3. Instantiate the object only once so it can be imported from anywhere in the project
settings = Settings.load()


def deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge `override` into `base` (override wins)."""
    merged = dict(base)
    for key, value in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def load_settings(
    experiment: str | None = None,
    base_path: str | Path = "config.toml",
    experiments_dir: str | Path = "experiments",
) -> Settings:
    """Load the base config, optionally overridden by experiments/<experiment>.toml.

    `experiment=None` loads only the base config. Otherwise the experiment
    file (which may contain just the keys that differ) is deep-merged over it.
    """
    base_file = Path(base_path)
    if not base_file.exists():
        raise FileNotFoundError(f"Config file not found at: {base_file.resolve()}")
    with open(base_file, "rb") as f:
        raw = tomllib.load(f)

    if experiment is not None:
        exp_file = Path(experiments_dir) / f"{experiment}.toml"
        if not exp_file.exists():
            raise FileNotFoundError(f"Experiment file not found at: {exp_file.resolve()}")
        with open(exp_file, "rb") as f:
            override = tomllib.load(f)

        # The file name is the experiment's identifier (CLI, results folder,
        # compose project, data dirs). A mismatching experiment_name declared
        # in the file would silently decouple those, so reject it.
        declared = override.get("runner", {}).get("experiment_name")
        if declared is not None and declared != experiment:
            raise ValueError(
                f"{exp_file.name}: experiment_name is '{declared}' but the file name "
                f"implies '{experiment}'. Rename the file or fix experiment_name."
            )

        raw = deep_merge(raw, override)
        # The file name always wins, so the base config's experiment_name never leaks in.
        raw.setdefault("runner", {})["experiment_name"] = experiment

    return Settings.model_validate(raw)
