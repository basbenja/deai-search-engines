"""Persist one benchmark execution and find completed results."""

import json
import logging
import math
import traceback

from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from numbers import Integral, Real
from pathlib import Path

from src.benchmark.metadata import deployment_metadata, execution_environment, host_metadata
from src.benchmark.runner import BenchmarkResult
from src.load_config import Settings

logger = logging.getLogger(__name__)
RESULT_FILES = ("summary.json", "runs.parquet", "relevance.parquet")


def _experiment_dir(results_dir: Path, experiment_name: str) -> Path:
    safe_name = "".join(
        c if c.isalnum() or c in "-_" else "_" for c in experiment_name
    )
    return results_dir / safe_name


def _json_value(value):
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, Integral):
        return value if isinstance(value, int) else int(value)
    if isinstance(value, Real):
        return float(value) if math.isfinite(value) else None
    return value


def _write_json(path: Path, data: dict) -> None:
    temp = path.with_suffix(".json.tmp")
    temp.write_text(
        json.dumps(_json_value(data), indent=2, default=str, allow_nan=False),
        encoding="utf-8",
    )
    temp.replace(path)

@contextmanager
def record_execution(
    config: "Settings", results_dir: Path, *, engine: str, metadata: dict | None = None
) -> Generator[Path]:
    """Create the execution record before setup and finalize it on exit."""
    experiment_name = config.experiment.experiment_name
    started_at = datetime.now(UTC)
    execution_id = f"{started_at:%Y%m%d-%H%M%S-%f}"
    out_dir = _experiment_dir(results_dir, experiment_name) / engine / execution_id
    out_dir.mkdir(parents=True)

    metadata_file = out_dir / "metadata.json"
    if metadata is None:
        metadata = {}
    metadata.update(
        experiment_name=experiment_name,
        execution_id=execution_id,
        started_at=started_at.isoformat(),
        ended_at=None,
        status="running",
    )
    _write_json(metadata_file, metadata)
    logger.info("Execution directory: %s", out_dir.resolve())

    try:
        _write_json(out_dir / "config.json", config.model_dump(mode="json"))
        metadata.update(
            host=host_metadata(),
            environment=execution_environment(),
            deployment=deployment_metadata(config, engine),
            engine={"name": engine, "version": None, "info": None},
            dataset={
                "identifier": None,
                "query_families": None,
                "query_sources": None,
                "query_count": None,
                "requested_documents": config.benchmark.doc_limit,
                "indexed_documents": None,
            },
        )
        _write_json(metadata_file, metadata)
        yield out_dir
    except BaseException as error:
        metadata["status"] = "failed" if isinstance(error, Exception) else "incomplete"
        metadata["ended_at"] = datetime.now(UTC).isoformat()
        # Exception messages and source lines can contain connection details.
        metadata["error"] = {
            "type": type(error).__name__,
            "traceback": "".join(traceback.format_list([
                (frame.filename, frame.lineno, frame.name, None)
                for frame in traceback.extract_tb(error.__traceback__)
            ])),
        }
        try:
            _write_json(metadata_file, metadata)
        except OSError:
            logger.exception("Could not finalize execution metadata in %s", out_dir)
        raise
    else:
        if metadata["status"] == "running":
            metadata["status"] = "completed"
        metadata["ended_at"] = datetime.now(UTC).isoformat()
        _write_json(metadata_file, metadata)


def save_results(
    result: "BenchmarkResult", out_dir: Path, *, include_summary: bool = True
) -> None:
    """Write the benchmark artifacts in the existing formats."""
    attempts = result.attempts if result.attempts is not None else result.runs
    attempts.to_parquet(out_dir / "runs.parquet")
    result.relevance.to_parquet(out_dir / "relevance.parquet")
    if result.judgment_coverage is not None:
        result.judgment_coverage.to_parquet(out_dir / "judgment_coverage.parquet")
    if include_summary:
        save_summary(result.summary(), out_dir)


def save_summary(summary: dict, out_dir: Path) -> None:
    _write_json(out_dir / "summary.json", summary)


def _read_json_object(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def latest_completed_execution(results_dir: Path, experiment_name: str, engine: str) -> Path | None:
    """Find a completed execution, including historical three-file results."""
    experiment_dir = _experiment_dir(results_dir, experiment_name) / engine
    if not experiment_dir.is_dir():
        return None

    # Historical folder names used local time. File times also order them
    # alongside execution IDs that use UTC.
    summaries = sorted(
        (path for path in experiment_dir.glob("*/summary.json") if path.is_file()),
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )
    for summary_file in summaries:
        execution = summary_file.parent
        files = [execution / name for name in RESULT_FILES]
        if not all(path.is_file() and path.stat().st_size > 0 for path in files):
            continue

        metadata_file = execution / "metadata.json"
        config_file = execution / "config.json"
        if metadata_file.exists() or config_file.exists():
            metadata = _read_json_object(metadata_file)
            if (
                metadata is None
                or metadata.get("status") != "completed"
                or metadata.get("experiment_name") != experiment_name
                or not config_file.is_file()
            ):
                continue

        if _read_json_object(summary_file) is not None:
            return execution
    return None
