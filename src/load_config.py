import tomllib
from pathlib import Path
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Section(BaseModel):
    # Unknown keys are an error, not silently ignored: a typo or a key left
    # over from an old layout (e.g. [elasticsearch] nodes) must not be skipped.
    model_config = ConfigDict(extra="forbid")


# 1. Define a BaseModel class for each [section] of config.toml
Engine = Literal["elasticsearch", "manticoresearch", "postgres"]
QueryType = Literal["keyword", "phrase"]


class ExperimentConfig(Section):
    """What is being run. In experiments/<name>.toml, experiment_name is the file name."""
    experiment_name: str = "base_experiment"
    # Mandatory, no default: the experiment runs once per engine listed here,
    # with exactly the same settings, one engine after the other.
    engines: list[Engine] = Field(min_length=1)

    @field_validator("engines")
    @classmethod
    def _no_duplicates(cls, engines: list[str]) -> list[str]:
        if len(set(engines)) != len(engines):
            raise ValueError(f"engines has duplicates: {engines}")
        return engines


class BenchmarkConfig(Section):
    """The workload and how it is measured: identical for both engines."""
    # Every time a new dataset is made available should be added to the list of Literals
    # Underscores only: dataset_name is also used as the engine table name.
    dataset_name: Literal["dbpedia", "fiqa", "trec_covid", "msmarco_dl"] = "dbpedia"
    k: int = 10
    repetitions: int = 5
    warmup: int = 1
    # None means no limit: the full corpus is indexed.
    doc_limit: int | None = None
    batch_size: int = 5000
    # Drop stopwords when analyzing TEXT fields (documents and queries). False keeps
    # them: lowercase + stemmer only.
    remove_stopwords: bool = False


class SearchConfig(Section):
    """How queries are run: identical for both engines."""
    # Fields to search, with optional ^boost, e.g. ["title^3", "text"].
    # None: all text fields of the dataset, equal weight.
    fields: list[str] | None = None
    # "keyword": bag-of-words match (a doc matching any term can rank).
    # "phrase": the query must appear as an exact sequence of terms.
    query_type: QueryType = "keyword"


class ClusterConfig(Section):
    """Topology shared by both engines, so they always run on the same cluster size."""
    nodes: Literal[1, 2, 3] = 1


class ResourcesPerNodeConfig(Section):
    """Docker limits applied to every node (container) of either engine."""
    cpus: float = 1.0      # CPU quota (compose `cpus`)
    memory: str = "1g"     # hard memory cap (compose `mem_limit`, swap disabled)


class DockerConfig(Section):
    sample_memory: bool = False
    compose_file: str = "docker-compose.yml"
    startup_timeout: int = 120
    shutdown_after_run: bool = True
    # Delete the experiment's data directory (infra/<engine>/data/experiments/<name>)
    # after a successful run. Only with shutdown_after_run: a running container
    # still uses it. A failed run keeps it, for inspection.
    delete_data_after_run: bool = True


class ElasticsearchConfig(Section):
    heap_per_node: str = "512m"   # JVM heap (ES_JAVA_OPTS); keep it <= half of memory
    # None: one shard per cluster node (1 node -> 1 shard, 3 nodes -> 3 shards)
    shards: int | None = None
    replicas: int = 0


class ManticoreConfig(Section):
    """Table layout, with the same meaning and defaults as [elasticsearch]."""
    # None: one shard per cluster node (1 node -> 1 shard, 3 nodes -> 3 shards)
    shards: int | None = Field(default=None, ge=1, le=3000)
    # Extra copies of each shard (Manticore's rf = replicas + 1)
    replicas: int = Field(default=0, ge=0)

    def one_shard_on_every_node(self, nodes: int) -> bool:
        """A single shard with a copy on every node (with 1 node: shards = 1,
        replicas = 0). A regular real-time table already has this layout
        (replicated through the cluster when nodes > 1), so no sharded table is
        needed, nor Manticore Buddy routing every request."""
        return self.shards == 1 and self.replicas == nodes - 1


class PostgresConfig(Section):
    """Server settings (passed as `postgres -c name=value`) and ranking. Single node only.

    Only the settings that change a measured result; the rest keep PostgreSQL's
    defaults. Memory sizes use PostgreSQL units (kB, MB, GB; case-sensitive).
    """
    # GIN index build: with the default (64MB) the build flushes and merges many
    # more times, which shows in the indexing time
    maintenance_work_mem: str = "512MB"
    # 0: one process per query. Default 2: with 1 CPU the workers only compete
    # with the main process for the same CPU quota.
    max_parallel_workers_per_gather: int = 0
    rank_function: Literal["ts_rank", "ts_rank_cd"] = "ts_rank"
    # Length normalization bit mask: 0 none, 1 = divide by 1 + log(length), ...
    rank_normalization: int = 1


# 2. Define the main class that groups all the sections
class Settings(Section):
    experiment: ExperimentConfig
    benchmark: BenchmarkConfig
    search: SearchConfig = Field(default_factory=SearchConfig)
    cluster: ClusterConfig
    resources_per_node: ResourcesPerNodeConfig
    docker: DockerConfig
    elasticsearch: ElasticsearchConfig
    # Optional sections: existing config files without them still load
    manticoresearch: ManticoreConfig = Field(default_factory=ManticoreConfig)
    postgres: PostgresConfig = Field(default_factory=PostgresConfig)

    @model_validator(mode="after")
    def _check_postgres_nodes(self) -> "Settings":
        # Postgres can't split one full-text index across nodes (that needs an
        # extension such as Citus), so it only runs on a single node.
        if "postgres" in self.experiment.engines and self.cluster.nodes != 1:
            raise ValueError(
                f"postgres runs on a single node, but cluster.nodes = {self.cluster.nodes}. "
                "Use nodes = 1 or remove postgres from engines."
            )
        return self

    @model_validator(mode="after")
    def _check_replicas(self) -> "Settings":
        # ES never puts a replica on the same node as its primary: with more
        # replicas than nodes - 1, some stay unassigned and the cluster is yellow.
        # Manticore rejects rf > nodes when the table is created.
        max_replicas = self.cluster.nodes - 1
        for name, section in (
            ("elasticsearch", self.elasticsearch),
            ("manticoresearch", self.manticoresearch),
        ):
            if section.replicas > max_replicas:
                raise ValueError(
                    f"{name}.replicas = {section.replicas} but a "
                    f"{self.cluster.nodes}-node cluster holds at most {max_replicas}"
                )
            # Default: one shard per node, so the index actually spreads over the cluster
            if section.shards is None:
                section.shards = self.cluster.nodes
        return self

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
        declared = override.get("experiment", {}).get("experiment_name")
        if declared is not None and declared != experiment:
            raise ValueError(
                f"{exp_file.name}: experiment_name is '{declared}' but the file name "
                f"implies '{experiment}'. Rename the file or fix experiment_name."
            )

        # engines is mandatory in every experiment file: inheriting it from
        # config.toml would silently act as a default.
        if "engines" not in override.get("experiment", {}):
            raise ValueError(
                f"{exp_file.name}: [experiment] engines is mandatory, e.g. "
                f'engines = ["elasticsearch", "manticoresearch"]'
            )

        raw = deep_merge(raw, override)
        # The file name always wins, so the base config's experiment_name never leaks in.
        raw.setdefault("experiment", {})["experiment_name"] = experiment

    return Settings.model_validate(raw)
