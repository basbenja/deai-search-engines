"""Sample Docker's reported memory usage for the benchmark's database nodes."""

import csv
import logging
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread

from src.orchestrate.docker_manager import DockerManager

logger = logging.getLogger(__name__)
INTERVAL_SECONDS = 2
UNITS = {unit: 1024**power for power, unit in enumerate(("B", "KiB", "MiB", "GiB", "TiB"))}


def memory_bytes(usage: str) -> int:
    """Convert the displayed usage portion of Docker's MemUsage field."""
    used = usage.split("/", 1)[0].strip()
    for unit, multiplier in reversed(UNITS.items()):
        if used.endswith(unit):
            return round(float(used.removesuffix(unit)) * multiplier)
    raise ValueError(f"Unrecognized Docker memory usage: {usage}")


@contextmanager
def sample_memory(docker: DockerManager, services: list[str], output: Path, enabled: bool):
    """Save per-node observations and update the run summary on exit."""
    summary = {}
    if not enabled:
        yield summary
        return

    summary.update(
        sample_count=0, failed_samples=0,
        min_total_bytes=None, avg_total_bytes=None, peak_total_bytes=None,
    )
    try:
        container_ids = docker.running_container_ids(services)
        if len(container_ids) != len(services):
            raise ValueError("Some database containers are missing")
        stream = output.open("w", newline="", encoding="utf-8")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        logger.warning("Cannot start Docker memory sampler: %s", error)
        summary["failed_samples"] = 1
        yield summary
        return

    with stream:
        writer = csv.writer(stream)
        writer.writerow((
            "elapsed_seconds", "container", "memory_bytes",
            "running_min_bytes", "running_avg_bytes", "running_peak_bytes",
        ))
        stream.flush()
        start = time.monotonic()
        stop = Event()
        container_totals: dict[str, tuple[int, int, int]] = {}
        total_bytes_sum = 0

        def capture():
            nonlocal total_bytes_sum
            try:
                stats = subprocess.run(
                    ["docker", "stats", "--no-stream", "--format", "{{.Name}}\t{{.MemUsage}}", *container_ids],
                    check=True, capture_output=True, text=True, timeout=5,
                )
                rows = [line.split("\t", 1) for line in stats.stdout.splitlines()]
                readings = {name: memory_bytes(usage) for name, usage in rows}
                if len(readings) != len(container_ids) or any(value <= 0 for value in readings.values()):
                    raise ValueError("Docker returned incomplete memory stats")
                elapsed = round(time.monotonic() - start, 3)
                sample_count = summary["sample_count"] + 1
                updated_totals = {}
                for name, value in readings.items():
                    minimum, peak, cumulative = container_totals.get(name, (value, value, 0))
                    minimum = min(minimum, value)
                    peak = max(peak, value)
                    cumulative += value
                    updated_totals[name] = (minimum, peak, cumulative)
                    writer.writerow((elapsed, name, value, minimum, round(cumulative / sample_count), peak))
                stream.flush()
                container_totals.update(updated_totals)
                total_bytes = sum(readings.values())
                total_bytes_sum += total_bytes
                summary.update(
                    sample_count=sample_count,
                    min_total_bytes=min(summary["min_total_bytes"] or total_bytes, total_bytes),
                    avg_total_bytes=round(total_bytes_sum / sample_count),
                    peak_total_bytes=max(summary["peak_total_bytes"] or 0, total_bytes),
                )
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                summary["failed_samples"] += 1
                if summary["failed_samples"] == 1:
                    logger.warning("Docker memory sample failed: %s", error)

        def poll():
            while not stop.wait(INTERVAL_SECONDS):
                capture()

        capture()
        sampler = Thread(target=poll)
        sampler.start()
        try:
            yield summary
        finally:
            stop.set()
            sampler.join()
            capture()
